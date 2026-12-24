"""web_search, web_read and web_extract, and their routing.

Routing is a fixed decision table (no model in the loop); ROUTING.md lists the rules. Every
response carries a `route` list that says which step ran, why, how long it took and what it
returned, and an explicit outcome (search: ok | degraded | empty | failed; read: ok | incomplete |
failed), so a surprising answer can be traced to the step that produced it.
"""

import asyncio
import hashlib
import hmac
import json
import os
import sys
import time
from collections import Counter, deque

import httpx2 as httpx

from . import content, extract, feeds, multihop, routing, scholar, sources, wiki
from .cache import Cache, SingleFlight
from .config import Settings
from .excerpts import BranchReserve, Start, cap_service
from .keenable import CALL_SENT, LOW_CREDITS, KeenableSearch, initial_mode
from .net import FetchError, Fetcher, Response, restrict_destinations, retry_after_seconds
from .documents import Documents
from .render import OLD_BROWSER, Chrome, RenderError
from .response_budget import cap_passages, focus_of
from .search import (
    CODE_QUERY, DDGSearch, SITE_OP, SITE_URL_RE, SearchError, SearXNG, SiteScope, is_query_echo_spam,
    backfill_publication, merge_rrf, result, scoped, site_query as _site_query,
)

# Re-export the original helpers and error types alongside the service facade.
from .service_common import (
    DOCUMENT_HINT, DOCUMENT_SHARE, log, SKIP_EXCERPT_HOSTS, SKIP_EXCERPT_EXT, EXCERPT_FETCH_TIMEOUT, EXCERPT_EARLY_TIMEOUT,
    EXCERPT_QUORUM_OK, EXCERPT_MAX_PAGES, EXCERPT_MAX_BYTES, EXCERPT_PDF_MAX_PAGES, PDF_MAX_PAGES,
    QUOTED_PHRASE_RE, QUESTION_START, DIRECT_FILE_EXT, _is_direct_file_site_target,
    _is_structured_doc, _phrase_text, _quoted_phrases, _phrase_hits, _can_append_wiki, _can_excerpt,
    _normalize_exclude_domains, check_length, _EMBEDDED_HTTP_RE, _WAYBACK_PATH_RE, _PROXY_URL_PARAMS,
    _unwrap_proxy_urls, _domain_excluded, _excluded_source, NOTICE, MODES, DEPTHS, BACKENDS, RENDER, FORMATS, RAW_CACHE_MAX,
    REFUSAL, BROWSER_HINT, SECRET, SourcePolicy, now_iso, ms, BadRequest, Failure,
)
from .service_fusion import FusionMixin, wiki_hygiene
from .search_focus import SearchFocus
from .service_stream import StreamingMixin
from .service_read import ReadMixin, _compact_urls
from .llm import LLM
from .service_deep import DeepMixin
from .service_excerpts import ExcerptMixin


def _search_cache_key(
    query, mode, time_range, region, backend, excerpts, excerpt_chars, objective, policy,
    *, settings: Settings, max_results: int, fused: bool = False,
) -> str:
    # The visible window affects rescue ranking. Fused branches also have a smaller fetch pool.
    # Never write a provider credential to the SQLite key.
    key = (settings.keenable_api_key or "").strip()
    active = settings.keenable_enabled and backend == "auto" and mode != "news" and bool(key or settings.egress_proxy)
    tenant = hmac.digest(key.encode(), b"retrieval/search-cache/v16", "sha256")[:16].hex() if active and key else None
    # Streaming responses are final, not reusable unsliced pools.
    wiki_window = not fused and excerpts and mode != "news" and backend != "ddgs" and settings.wikipedia_fast_path
    return json.dumps([
        "v16", max_results if active or wiki_window else None, fused, active, tenant, bool(settings.egress_proxy),
        settings.keenable_mode.strip().lower(), initial_mode(query, settings) if active else None,
        settings.keenable_hedge_enabled, settings.keenable_rescue_enabled, settings.wikipedia_fast_path,
        " ".join(query.lower().split()), _site_query(query)[0], mode, time_range, region, backend,
        bool(excerpts), int(excerpt_chars) if excerpts else 0,
        " ".join((objective or "").split()), policy,
    ])


def _excerpt_summary(query):
    """Report public coverage after filtering and display caps, not scheduler work."""
    rows = query["results"]
    available = [r for r in rows if r.get("excerpts")]
    for row in rows:
        if row.get("excerpts"):
            row.setdefault("excerpt_source", "provider")
        else:
            row.pop("excerpt_source", None)
    counts = Counter(r["excerpt_source"] for r in available)
    for step in query["route"]:
        if step.get("step") == "excerpts":
            # Keep the historical scheduler count separately. The displayed
            # fraction counts unique attempted rows including ready evidence.
            step["planned"] = step["attempted"]
            step.update(attempted=max(len(available), step.pop("rows_considered", 0)),
                        ok=len(available), matched=sum(bool(r.get("excerpt_matched")) for r in available),
                        provider=counts["provider"], cached=counts["cached"], live=counts["live"])


def code_version() -> str:
    """A hash of this package's source. Cache keys carry it, so a deploy never serves documents
    shaped or routed by the previous code (the old rows expire and get purged)."""
    h = hashlib.sha256()
    pkg = os.path.dirname(__file__)
    for name in sorted(os.listdir(pkg)):
        if name.endswith(".py"):
            with open(os.path.join(pkg, name), "rb") as f:
                h.update(name.encode() + f.read())
    return h.hexdigest()[:12]


class Service(ReadMixin, ExcerptMixin, FusionMixin, StreamingMixin, DeepMixin):
    _search_cache_key = staticmethod(_search_cache_key)

    async def _shared(self, key, run):
        value, joined = await self.flight.do(key, run, copy_shared=True)
        if joined:
            self.counts["singleflight.shared"] += 1
        return value

    async def _cached_search(self, key, news, fresh, run):
        if not fresh and (hit := self.cache.get("search", key)):
            return {**hit, "cached": True}
        result = {**await run(), "searched_at": now_iso()}
        if result["outcome"] in ("ok", "empty", "degraded"):
            ttl = self.s.news_ttl if news else self.s.search_ttl
            if result["outcome"] == "degraded":
                ttl = self.s.degraded_ttl
            elif any(s.get("backend") == "keenable" and ("error" in s or "skipped" in s) for s in result["route"]):
                # Good answers from the free engines, kept only until Keenable is due back.
                ttl = min(ttl, max(self.s.degraded_ttl, self.keenable.resumes_in))
            self.cache.set("search", key, result, ttl)
        return {**result, "cached": False}

    def _web_search(self, query, news, limit, time_range, region, backend, **options):
        # DDGS uses country-language, SearXNG uses language-COUNTRY.
        country, _, language = (region or "").partition("-")
        country = "GB" if country == "uk" else country.upper()
        lang = "all" if region == "wt-wt" else (f"{language}-{country}" if language else None)
        if "_search_uncached" in self.__dict__ or type(self)._search_uncached is not Service._search_uncached:
            options = {}  # Legacy positional-only overrides.
        return self._search_uncached(query, news, limit, time_range, region, lang, backend, **options)

    def __init__(self, s: Settings):
        self.s = s
        self.started = time.time()
        self.cache = Cache(os.path.join(s.data_dir, "cache.sqlite3"), s.cache_max_mb, code_version())
        self.flight = SingleFlight()
        self.large = asyncio.Lock()  # one body over LARGE_BODY is parsed at a time
        self.fetcher = Fetcher(s, self.cache)
        # httpx2, not httpx: httpx 0.28 loses a pooled connection for good when a request is cancelled at the wrong moment,
        # so after hours of cancelled searches every slot was stuck and all searches failed.
        self.internal = httpx.AsyncClient(trust_env=False, limits=httpx.Limits(max_connections=32))
        self.searxng = SearXNG(s, self.internal)
        self.keenable = KeenableSearch(s, self.cache)
        self.ddgs = DDGSearch(s)
        self.llm = LLM(s)
        self.documents = Documents()
        self.renderer = Chrome(s, self.internal, self.fetcher) if s.browser_url else None
        self.recent: deque[dict] = deque(maxlen=500)
        self.counts: Counter = Counter()
        self.backend_ms: Counter = Counter()

    async def close(self):
        await self.keenable.close()
        await self.llm.close()
        await self.searxng.close()
        await self.fetcher.close()
        await self.internal.aclose()

    def _can_keenable(self, news: bool, backend: str) -> bool:
        return (
            not news
            and backend == "auto"
            and self.keenable.available
            and "_search_uncached" not in self.__dict__
            and "search" not in self.searxng.__dict__
            and bool(self.s.egress_proxy or self.s.keenable_api_key)
        )

    def _can_render(self, render: str) -> bool:
        return self.renderer is not None and render != "never"

    # ---- diagnostics ----------------------------------------------------------------------

    def record(self, tool: str, client: str, start: float, summary: dict) -> int:
        took = ms(start)
        entry = {"ts": now_iso(), "tool": tool, "client": client, "ms": took, **summary}
        self.recent.append(entry)
        self.counts[f"tool.{tool}"] += 1
        print(json.dumps(entry, ensure_ascii=False), file=sys.stdout, flush=True)
        return took

    def note(self, backend: str, took: int, ok: bool):
        self.counts[f"{backend}.calls"] += 1
        self.counts[f"{backend}.{'ok' if ok else 'errors'}"] += 1
        self.backend_ms[backend] += took

    async def health(self) -> dict:
        async def probe(name, url, **kw):
            start = time.monotonic()
            try:
                r = await self.internal.get(url, timeout=4, **kw)
                return name, {"ok": r.status_code < 500, "status": r.status_code, "ms": ms(start)}
            except httpx.HTTPError as e:
                return name, {"ok": False, "error": type(e).__name__, "ms": ms(start)}

        async def search_quality():
            return "search_quality", await self.searxng.quality()

        probes = [probe("searxng", f"{self.s.searxng_url}/healthz"), self._probe_egress(), search_quality()]
        if self.renderer:
            probes.append(self._probe_browser())
        backends = dict(await asyncio.gather(*probes))
        if not self.renderer:
            backends["browser"] = {"ok": True, "enabled": False, "note": OLD_BROWSER if self.s.crawl4ai_url.strip()
                                   else "optional render profile is off"}
        backends["ddgs"] = {"ok": True, "role": "news dates and news fallback; not probed", "news": self.ddgs.news_backends}
        if self.s.keenable_enabled:
            keenable = {"ok": self.keenable.available, "key_out_of_credits": self.keenable.out_of_credits}
            left = self.keenable.credits_remaining
            if self.keenable.out_of_credits:
                keenable["note"] = "add credits at the provider; " + (
                    "using the slower-paced public pool" if self.keenable.public else "searches use the free engines")
            elif left is not None and left < LOW_CREDITS:
                keenable["note"] = f"{left:,} credits left at the provider"
            backends["keenable"] = keenable
        # Searches still work without Keenable, so it is reported but doesn't fail the check.
        return {"ok": all(v["ok"] for k, v in backends.items() if k != "keenable"), "backends": backends}

    async def _probe_browser(self):
        start = time.monotonic()
        try:
            await self.renderer.endpoint()
            return "browser", {"ok": True, "ms": ms(start)}
        except Exception as e:
            return "browser", {"ok": False, "error": type(e).__name__, "ms": ms(start)}

    async def _probe_egress(self):
        """The egress proxy should refuse a private address. Its refusal is the healthy answer."""
        start = time.monotonic()
        if not self.s.egress_proxy:
            return "egress", {"ok": False, "error": "no egress proxy configured; fetches go direct"}
        try:
            async with httpx.AsyncClient(proxy=self.s.egress_proxy, trust_env=False) as c:
                r = await c.get("http://10.255.255.1/", timeout=4)
            ok = r.status_code in (403, 407, 503)
            return "egress", {"ok": ok, "refuses_private": ok, "status": r.status_code, "ms": ms(start)}
        except httpx.HTTPError as e:
            return "egress", {"ok": False, "error": type(e).__name__, "ms": ms(start)}

    def stats(self) -> dict:
        backends = {}
        for key, n in self.counts.items():
            if key.endswith(".calls"):
                b = key[: -len(".calls")]
                backends[b] = {
                    "calls": n,
                    "errors": self.counts.get(f"{b}.errors", 0),
                    "avg_ms": round(self.backend_ms[b] / n) if n else None,
                }
        return {
            "uptime_s": int(time.time() - self.started),
            "tools": {k[5:]: v for k, v in self.counts.items() if k.startswith("tool.")},
            "backends": backends,
            "keenable_requests": self.keenable.request_stats(),
            "llm": dict(self.llm.stats),
            "cache": self.cache.stats(),
            "http": {"requests": self.fetcher.requests, "retries": self.fetcher.retries, "pending": self.fetcher.pending,
                     "hosts_tracked": len(self.fetcher.host_next)},
            "inflight_shared": self.counts.get("singleflight.shared", 0),
            "render_enabled": self.renderer is not None,
            "settings": {k: v for k, v in vars(self.s).items() if "token" not in k and "key" not in k},
        }

    # ---- web_search --------------------------------------------------------------------------

    async def search(self, queries: list[str], *, mode: str = "general", max_results: int = 8,
                     time_range: str | None = None, region: str = "us-en", backend: str = "auto",
                     objective: str | None = None,
                     excerpts: bool = False, excerpt_chars: int | None = None,
                     exclude_domains: list[str] | None = None, include_domains: list[str] | None = None,
                     start_date: str | None = None, end_date: str | None = None,
                     fuse: bool = False, compact: bool = False, depth: str = "standard",
                     fresh: bool = False, client: str = "?") -> dict:
        start = time.monotonic()
        if mode not in MODES:
            raise BadRequest(f"mode must be one of {MODES}")
        if backend not in BACKENDS:
            raise BadRequest(f"backend must be one of {BACKENDS}")
        if backend == "ddgs" and mode != "news":
            raise BadRequest("backend ddgs serves news only; use auto or searxng for general search")
        queries = [q.strip() for q in dict.fromkeys(queries) if q and q.strip()]
        if not queries:
            raise BadRequest("at least one non-empty query is required")
        if len(queries) > self.s.max_queries:
            raise BadRequest(f"at most {self.s.max_queries} queries per call ({len(queries)} given)")
        check_length("query", *queries)
        check_length("objective", objective)
        max_results = max(1, min(int(max_results), 20))
        explicit_cap = excerpts and excerpt_chars is not None
        excerpt_chars = 2200 if excerpt_chars is None else max(500, min(int(excerpt_chars), 12000))
        obj = (objective or "").strip() or None
        if depth not in DEPTHS:
            raise BadRequest(f"depth must be one of {DEPTHS}")
        deep = depth == "deep" and self.llm.enabled and mode == "general" and not fuse
        policy = SourcePolicy.parse(include_domains, exclude_domains, start_date, end_date, time_range)
        excluded = policy.domains
        CALL_SENT.set([0])  # this request's own context, shared by its queries
        with restrict_destinations((lambda url: _domain_excluded(url, excluded)) if excluded else None):
            if fuse and len(queries) > 1:
                options = (mode, max_results, time_range, region, backend, fresh, excerpts, excerpt_chars, policy, obj)
                out = [await self._or_failed(" | ".join(queries), self._shared(
                    ("fused", tuple(queries), *options), lambda: self._search_fused(queries, *options)))]
            else:
                out = await asyncio.gather(*(
                    self._or_failed(q, self._deep_one(q, max_results, time_range, region, backend, fresh, excerpt_chars, policy, obj)
                                    if deep and SiteScope.parse(q) is None and not SECRET.search(f"{q} {obj or ''}") else
                                    self._search_one(q, mode, max_results, time_range, region, backend, fresh, excerpts,
                                                     excerpt_chars, policy, obj))
                    for q in queries
                ))
        if policy.dated:
            for query in out:
                rows = query["results"] = policy.dated_rows(query["results"])
                for rank, row in enumerate(rows, 1):
                    row["rank"] = rank
                if not rows and query["outcome"] == "ok":
                    query["outcome"] = "empty"
                elif not rows and query["outcome"] == "degraded":
                    query.update(outcome="failed", error={"kind": "search_failed",
                                 "message": "some engines failed and no dated results remain; see route"})
                query["route"].append({"step": "published_at", "start_date": start_date, "end_date": end_date,
                                       "undated": "omitted", "results": len(rows)})
        # Presentation only: retain the provider evidence pool for ranking and
        # the cache, including when an explicit 2200 shares an adaptive entry.
        if explicit_cap:
            def cap():
                for query in out:
                    focus = focus_of(query, obj)
                    for row in query["results"]:
                        cap_passages(row, excerpt_chars * DOCUMENT_SHARE if row.get("document") else excerpt_chars, focus)

            await asyncio.to_thread(cap)
        if excerpts:
            for query in out:
                _excerpt_summary(query)
        if compact:
            for query in out:
                for row in query["results"]:
                    _compact_urls(row)
                    if row.get("excerpts"):
                        snippet = " ".join((row.get("snippet") or "").split())
                        if snippet in " ".join(" ".join(row["excerpts"]).split()):
                            row.pop("snippet", None)
        took = self.record("web_search", client, start, {
            "queries": len(queries), "mode": mode, "excerpts": bool(excerpts), "fuse": bool(fuse),
            "backends": [s["backend"] for q in out for s in q["route"] if "backend" in s],
            "outcomes": [q["outcome"] for q in out],
            "cached": sum(q["cached"] for q in out),
        })
        # The oldest answer in the batch, so a cached one never looks new.
        searched_at = min([q.pop("searched_at") for q in out if "searched_at" in q], default=now_iso())
        return {"notice": NOTICE + (DOCUMENT_HINT if excerpts and mode == "general" else ""), "searched_at": searched_at, "duration_ms": took, "queries": out}

    async def _or_failed(self, query: str, search) -> dict:
        """A bug or an odd upstream answer fails this query, not the whole batch."""
        try:
            return await search
        except Exception as e:
            log.exception("search failed")
            return {"query": query, "outcome": "failed", "results": [], "route": [], "cached": False,
                    "error": {"kind": "internal_error", "message": f"{type(e).__name__}: {str(e)[:160]}"}}

    async def _deep_one(self, query, max_results, time_range, region, backend, fresh, chars, policy, objective) -> dict:
        key = f"deep:{max_results}:" + self._search_cache_key(query, "general", time_range, region, backend, True, chars, objective, policy,
                                               settings=self.s, max_results=max_results)

        def run():
            return self._search_deep(query, max_results, time_range, region, backend, fresh, chars, policy, objective)

        res = await self._shared(("search", key, fresh), lambda: self._cached_search(key, False, fresh, run))
        res["query"] = query
        return res

    async def _search_one(self, query, mode, max_results, time_range, region, backend, fresh,
                          excerpts: bool = False, excerpt_chars: int = 2500,
                          policy: SourcePolicy = SourcePolicy(), objective: str | None = None) -> dict:
        excluded = policy.domains
        if SECRET.search(query):
            return {"query": query, "outcome": "failed", "results": [], "route": [], "cached": False,
                    "error": {"kind": "sensitive_query", "message": "the query looks like it contains a credential; "
                              "queries go to public search engines, so remove it and search again"}}
        news = mode == "news"
        site, terms = _site_query(query)
        scope = SiteScope.parse(query)
        focus_obj = objective or terms
        key = self._search_cache_key(
            query, mode, time_range, region, backend, excerpts, excerpt_chars, objective, policy,
            settings=self.s, max_results=max_results,
        )

        # Fast-path streaming pipeline for uncached general searches with excerpts=True:
        # runs Wikipedia MediaWiki API in parallel with unbundled per-engine SearXNG calls,
        # early-commits when Wikipedia already covers non-time-sensitive entity queries cleanly,
        # and otherwise overlaps non-Wikipedia excerpt fetches with slower search engines.
        _, is_site_wiki, _ = wiki.strip_wiki_site(query)
        has_other_site = bool(SITE_OP.search(query)) and not (is_site_wiki and scope and not scope.path and scope.host in ("wikipedia.org", "en.wikipedia.org"))
        can_wiki = (
            excerpts
            and not news
            and backend != "ddgs"
            and self.s.wikipedia_fast_path
            and "_search_uncached" not in self.__dict__
            and not policy.dated and not policy.allow
            and not has_other_site
            and not CODE_QUERY.search(query)
            and not _domain_excluded("https://en.wikipedia.org/wiki/Main_Page", excluded)
        )

        if can_wiki:
            key = "stream:" + key

        def run():
            if can_wiki:
                return self._search_one_streaming(
                    query, focus_obj, max_results, time_range, region, backend, fresh, excerpt_chars, policy,
                    is_site_wiki=is_site_wiki,
                )
            return self._web_search(
                query, news, 20, time_range, region, backend,
                objective=focus_obj if objective or site else None, excerpts=excerpts,
                excerpt_chars=excerpt_chars, visible_results=max_results, policy=policy, fresh=fresh,
            )

        # site:<one document> asks what that document says, so read it alongside the search.
        named = result("https://" + site, site, "", "direct", ["direct"], None) if excerpts and scope and scope.path and not news else None
        if named and (_excluded_source(named, excluded) or policy.dated):
            named = None
        reading = asyncio.create_task(self._read_named(named["url"], focus_obj, excerpt_chars, fresh, excluded)) if named else None
        try:
            res = await self._shared(
                ("search", key, fresh, max_results, query, objective, excerpt_chars), lambda: self._cached_search(key, news, fresh, run),
            )
            # If the search found only pages below the address, it is a section rather than a document.
            hits = {r.get("canonical_url") for r in scoped(res["results"], scope)}
            exact = named and (not hits or named["canonical_url"] in hits or site.lower().endswith(DIRECT_FILE_EXT))
            document = await reading if exact else None
        finally:
            if reading:
                reading.cancel()
        res["query"] = query
        if can_wiki:
            if res["cached"]:
                # Streaming cache entries already include all document reads.
                for row in res["results"]:
                    if row.get("excerpt_source") == "live":
                        row["excerpt_source"] = "cached"
                for step in res["route"]:
                    if step.get("step") == "excerpts":
                        step.update(fetch_starts=0, attempted=0, speculative_ok=0, refills=0)
            return res
        res["route"] = list(res.get("route") or [])
        raw_results = scoped(res["results"], scope)
        if excerpts and site and _is_direct_file_site_target(site, len(raw_results)):
            direct = result("https://" + site, site, "", "direct", ["direct"], None)
            if direct and not any(r.get("canonical_url") == direct["canonical_url"] for r in raw_results):
                raw_results = [direct, *raw_results]
        if excluded:
            raw_results = [r for r in raw_results if not _excluded_source(r, excluded)]
        if objective and len(raw_results) > 1 and not any(r.get("backend") == "keenable" for r in raw_results):
            raw_results = merge_rrf(raw_results, query=query, objective=focus_obj)
        free = not news and not any(r.get("backend") == "keenable" for r in raw_results)
        if free:
            raw_results = wiki_hygiene(raw_results, query)
        raw_results = policy.dated_rows(raw_results, recover=excerpts)
        if document:
            document = {**next((r for r in raw_results if r["canonical_url"] == named["canonical_url"]), named), **document, "rank": 1}
            raw_results = [r for r in raw_results if r["canonical_url"] != named["canonical_url"]]
            max_results -= 1
        rows = [{**r, "rank": i} for i, r in enumerate(raw_results[:max_results], 2 if document else 1)]
        if excerpts and rows:
            local = free and (not self._can_keenable(news, backend) or any(r.get("backend") == "searxng" for r in rows))
            evidence = SearchFocus.for_query(focus_obj) if local and not objective else None
            rows = await self._attach_excerpts(query, rows, excerpt_chars, res["route"], fresh, objective=focus_obj,
                                               excluded=excluded, evidence=evidence)
        if document:
            rows = [document, *(({**r, "rank": i}) for i, r in enumerate(rows, 2))]
            res["route"].append({"step": "document", "chars": len(document["excerpts"][0])})
        res["results"] = rows
        if not rows and res["outcome"] == "ok":
            res["outcome"] = "empty"
        elif rows and res["outcome"] == "empty":
            res["outcome"] = "ok"
        elif res["outcome"] == "failed" and any(row.get("excerpts") for row in rows):
            # The engines failed, but a direct site: document supplied actual evidence.
            res["outcome"] = "degraded"
            res.pop("error", None)
        return res

    async def _search_uncached(
        self,
        query,
        news,
        max_results,
        time_range,
        region,
        lang,
        backend,
        *,
        objective: str | None = None,
        on_batch=None,
        excerpts: bool = False,
        excerpt_chars: int = 1600,
        policy: SourcePolicy = SourcePolicy(),
        visible_results: int | None = None,
        fresh: bool = False,
    ) -> dict:
        scope = SiteScope.parse(query)
        excluded = policy.domains
        engine_query = policy.hint(query)

        def candidates(rows):
            rows = scoped(rows, scope)
            if policy.allow or policy.dated:
                rows = [r for r in rows if not _excluded_source(r, excluded)]
                rows = policy.dated_rows(rows, recover=excerpts)
            return rows

        route, merged, seen = [], [], {}
        engine_failed = False  # the answer may be missing something
        no_keenable = False  # the free engines answer in its place, which is not a worse outcome by itself
        refused: set[str] = set()  # engines that refused our IP: DDGS must not hit them again
        errors: list[SearchError] = []

        def add(rows):
            for r in rows:
                if (old := seen.get(r["canonical_url"])) is None:
                    seen[r["canonical_url"]] = r
                    merged.append(r)
                else:  # the same story from another backend may carry the date the first lacked
                    backfill_publication(old, r)

        # Optional general search via Keenable with focused excerpts. Fall back to SearXNG
        # if disabled, rate-limited or no usable results remain after filtering.
        keenable_satisfied = False
        if self._can_keenable(news, backend):
            tk = time.monotonic()
            krows, kerrs = await self.keenable.search(
                query,
                objective=objective,
                max_results=max_results,
                visible_results=visible_results,
                time_range=time_range,
                excerpts=excerpts,
                excerpt_chars=excerpt_chars,
                fresh=fresh,
                **({"policy": policy} if excluded or policy.dated else {}),
            )
            self.note("keenable", ms(tk), bool(krows) or not kerrs)
            clean_k = [
                r for r in policy.dated_rows(scoped(krows, scope))
                if not _excluded_source(r, excluded)
                and not is_query_echo_spam(r.get("url") or r.get("canonical_url") or "", r.get("title") or "", query)
            ]
            step_k = {"backend": "keenable", "ms": ms(tk), "results": len(clean_k)}
            if kerrs:
                no_keenable = True
                step_k["error"] = kerrs[0]
            route.append(step_k)
            if clean_k:
                add(clean_k)
            # Only fall back to SearXNG if Keenable errored/rate-limited or returned 0 clean results;
            # legitimate 1-2 result answers on hyper-specific queries should return fast without a 2.5s stall.
            if (clean_k and not kerrs) or len(clean_k) >= 3:
                keenable_satisfied = True
                engine_failed = bool(kerrs)
        elif not news and backend == "auto" and self.s.keenable_enabled and not self.keenable.available:
            no_keenable = True
            route.append({"backend": "keenable", "skipped": "cooldown", "ms": 0})

        reason = "backend=ddgs" if backend == "ddgs" else None
        if backend != "ddgs" and not keenable_satisfied:
            t = time.monotonic()
            try:
                rows, unresponsive = await self.searxng.search(
                    engine_query, news=news, time_range=time_range, language=lang,
                    objective=objective, on_batch=on_batch,
                )
                self.note("searxng", ms(t), bool(rows) or not unresponsive)
                rows = candidates(rows)
                add(rows)
                step = {"backend": "searxng", "ms": ms(t), "results": len(rows)}
                if unresponsive:
                    step["unresponsive_engines"] = unresponsive
                    # Two engines that answered are a full search, whatever happened to a third.
                    engine_failed = news or len({e for r in rows for e in r["engines"]}) < 2
                    # "bing news: CAPTCHA" -> "bing", the name DDGS uses for the same upstream
                    refused = {u.split(":", 1)[0].strip().removesuffix(" news") for u in unresponsive if REFUSAL.search(u)}
                route.append(step)
                if news and not rows and unresponsive and backend == "auto":
                    reason = f"searxng returned nothing and {len(unresponsive)} engine(s) failed"
                elif news and rows and backend == "auto" and not any(r["published_at"] for r in rows):
                    # With a time range SearXNG's news comes only from bing news, which it returns
                    # without dates; DDGS's news endpoints carry them.
                    reason = "searxng news results carry no dates"
                elif news and backend == "auto" and len(rows) < 4:
                    reason = f"searxng news returned only {len(rows)} result(s)"
            except SearchError as e:
                self.note("searxng", ms(t), False)
                errors.append(e)
                route.append({"backend": "searxng", "ms": ms(t), "error": e.kind, "detail": str(e)})
                if news and backend == "auto":
                    reason = f"searxng failed ({e.kind})"

        # News only: one DDGS attempt when SearXNG failed rather than answered, or for dates. A
        # failed general query stays failed so callers can decide whether to retry or fall back.
        if reason:
            names = self.ddgs.plan(skip=refused)
            t = time.monotonic()
            if not names:
                route.append({"backend": "ddgs", "reason": reason, "skipped": "its engines just failed in searxng"})
            else:
                try:
                    rows = await self.ddgs.search(engine_query, time_range=time_range, region=region,
                                                  max_results=max_results, names=names)
                    self.note("ddgs", ms(t), True)
                    rows = candidates(rows)
                    add(rows)
                    if reason.endswith("no dates"):
                        merged.sort(key=lambda r: not r["published_at"])  # stable: dated first, ranks kept
                    route.append({"backend": "ddgs", "engines": names, "reason": reason, "ms": ms(t), "results": len(rows)})
                except SearchError as e:
                    self.note("ddgs", ms(t), False)
                    errors.append(e)
                    route.append({"backend": "ddgs", "engines": names, "reason": reason, "ms": ms(t), "error": e.kind, "detail": str(e)})

        results = policy.dated_rows(merged, recover=excerpts)[:max_results]
        for i, r in enumerate(results, 1):
            r["rank"] = i
        res = {"query": query, "results": results, "route": route}
        # Without Keenable, finding nothing is never proof that nothing exists.
        trouble = engine_failed or bool(errors) or (no_keenable and not results)
        if results:
            res["outcome"] = "degraded" if trouble else "ok"
        elif not trouble:
            res["outcome"] = "empty"  # every engine answered and none had anything: a real empty result
        else:
            res["outcome"] = "failed"
            kind = "rate_limited" if any(e.kind == "rate_limited" for e in errors) else "search_failed"
            res["error"] = {"kind": kind, "message": "search backends failed, so an empty result says nothing about the topic; see route"}
        return res
