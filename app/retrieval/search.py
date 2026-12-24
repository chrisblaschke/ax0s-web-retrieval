"""Search backends: SearXNG (primary) and DDGS (news dates and news fallback)."""

import asyncio
from collections import defaultdict
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import posixpath
import re
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

import httpx2 as httpx
from ddgs import DDGS
from ddgs.engines import ENGINES
from ddgs.exceptions import RatelimitException, TimeoutException

from . import content
from .config import Settings
from .service_common import encodable
from .urls import URLRejected, host_of, normalize

TIME_RANGES = {"day": "d", "week": "w", "month": "m", "year": "y"}
# Upstream families: pairing engines from distinct families gives independent indices per query.
ENGINE_FAMILY = {"duckduckgo": "ddg", "duckduckgo web": "ddg"}
# Per-engine pacing (scaled by search_interval; 0 in tests stays 0). DuckDuckGo and Yandex take two
# full batches at once, then 2.5 a second, about what they were already serving at full load.
ENGINE_PACE_SCALE = {"yahoo": 100.0, "yandex": 20.0, "brave": 20.0, "duckduckgo": 4.0, "duckduckgo web": 20.0}
ENGINE_BURST = {"yandex": 16, "duckduckgo web": 16}
ENGINE_CONCURRENCY = {"yandex": 8, "duckduckgo web": 8, "yahoo": 1, "brave": 1, "duckduckgo": 1}
QUOTED_PHRASE_RE = re.compile(r'"([^"]{2,80})"')
SITE_EXTRACT_RE = re.compile(r"(?<![-\w])site:([^\s]+)", re.I)
SPAM_HOSTS = frozenset((
    "wordplays.com", "crosswordtracker.com", "crosswordsolver.org", "danword.com",
    "crossword-clue.com", "crosswordheaven.com", "grokipedia.com", "dreamstime.com",
    "design-encyclopedia.com", "gemtracks.com", "casemine.com",
))
SPAM_PATH_RE = re.compile(
    r"(?:/crossword-solver/|/photos-images/|/search(?:[-_]?results)?(?:/|\?|$)|/listing/[^/]+/results\b|"
    r"/discover/[^/]*%2b|[?&](?:tag|query|T)=)",
    re.I,
)
JOB_QUERY_RE = re.compile(r"\b(?:job|jobs|career|hiring|salary|vacancy|recruiter|linkedin)\b", re.I)
ECHO_ENC_RE = re.compile(r"(?:%22|%2b|\+[^/]+\+[^/]+\+)", re.I)
ECHO_QUERY_SPACE_RE = re.compile(r"%20[^&]*%20[^&]*%20", re.I)


SITE_URL_RE = re.compile(r'(?<!\S)site:([\w.-]+\.[\w-]{2,}\.?(?:/[^\s"]*)?)(?=\s|$)', re.I)
STRAGGLER_SECONDS = 0.60  # for the second engine, once the first has answered well
SPARSE_SECONDS = 2.0  # for the second engine, when the first found only a few pages
EXTRA_SECONDS = 0.15  # for optional engines, once the main ones have answered
SPLIT_SECONDS = 2.0  # past this queue, give each query one engine and serve twice as many
MAX_QUEUE_SECONDS = 30.0  # past this queue, say so instead of waiting
# Longer inputs can yield an unparseable Yandex response or be skipped by DDG d.js.
QUERY_LIMITS = {"yandex": 400, "duckduckgo web": 499}
GENERAL_QUERY_LIMIT = min(QUERY_LIMITS.values())


def site_query(query: str) -> tuple[str | None, str]:
    """Only a single unquoted positive site: constrains the whole query, not OR or -site:."""
    site = SITE_URL_RE.search(query)
    if (
        not site or query.count('"', 0, site.start()) % 2
        or len(re.findall(r"\bsite:", query, re.I)) != 1
        or re.search(r"(?<!\S)OR(?!\S)|\|", query)
    ):
        return None, query
    terms = " ".join((query[:site.start()] + query[site.end():]).split())
    return site.group(1).rstrip(".,;)"), terms or query


def _scope_host(host: str) -> str:
    return host.encode("idna").decode("ascii").lower().rstrip(".").removeprefix("www.")


def _scope_path(path: str) -> str:
    decoded = unquote(path).replace("\\", "/")
    return posixpath.normpath("/" + decoded.lstrip("/")).rstrip("/").casefold()


@dataclass(frozen=True)
class SiteScope:
    host: str
    path: str

    @classmethod
    def parse(cls, query: str):
        target, _ = site_query(query)
        if not target:
            return None
        parts = urlsplit("https://" + target)
        try:
            return cls(_scope_host(parts.hostname), _scope_path(parts.path))
        except UnicodeError:
            return cls("", "")  # invalid IDNA must not silently broaden the search

    def matches(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("https", "http") or not parts.hostname or not self.host:
                return False
            host = _scope_host(parts.hostname)
            path = _scope_path(parts.path)
        except ValueError:
            return False
        return (host == self.host or host.endswith("." + self.host)) and (
            path == self.path or path.startswith(self.path + "/")
        )


def scoped(rows: list[dict], scope: SiteScope | None) -> list[dict]:
    if scope is None:
        return rows
    return [r for r in rows if scope.matches(r.get("url") or r.get("canonical_url") or "")]


def is_query_echo_spam(url: str, title: str, query: str) -> bool:
    """Detect SEO query-echo and synthetic search-result pages that parrot search queries
    in their URLs/titles without holding primary content."""
    low = (url or "").lower()
    if not low:
        return False
    host = host_of(low).removeprefix("www.")
    if host in SPAM_HOSTS:
        return True
    if host == "linkedin.com" and "/jobs/" in low and not JOB_QUERY_RE.search(query or ""):
        return True
    site_hosts = [
        h for m in SITE_EXTRACT_RE.finditer(query or "")
        if (h := m.group(1).split("/", 1)[0].strip(")\"'.,;").lower().removeprefix("www."))
    ]
    site_ok = any(host == sh or host.endswith("." + sh) for sh in site_hosts)
    try:
        qs = urlsplit(low).query
    except ValueError:
        qs = ""
    if not (site_ok or (host and host in (query or "").lower())):
        if SPAM_PATH_RE.search(low):
            return True
        # Catalogs also use s/q for item IDs. Match decoded words, not just a key.
        if qs and re.search(r"(?:^|&)(?:q|s|search)=", qs):
            words = set(content.WORD.findall((query or "").lower()))
            for key, value in parse_qsl(qs):
                if key not in {"q", "s", "search"}:
                    continue
                if "search results" in (title or "").lower():
                    return True
                if len(value.split()) >= 2 and len(words.intersection(content.WORD.findall(value))) >= 2:
                    return True
    if (ECHO_ENC_RE.search(low) or ECHO_QUERY_SPACE_RE.search(qs)) and not site_ok:
        # Encoded quotes/pluses inside a URL path almost always indicate an echoed search page.
        q_wo_site = SITE_EXTRACT_RE.sub(" ", query or "")
        site_toks = {t for sh in site_hosts for t in content.tokens(sh)}
        q_toks = set(content.tokens(q_wo_site)) - site_toks
        u_toks = set(content.tokens(unquote_plus(low)))
        if len(q_toks) >= 4 and len(q_toks & u_toks) >= 4:
            return True
    return False


def clean_rows(rows: list[dict], query: str) -> list[dict]:
    return [r for r in rows if not is_query_echo_spam(
        r.get("url") or r.get("canonical_url") or "", r.get("title") or "", query,
    )]


def sanitize_query_for_engine(query: str, engine: str) -> str:
    """Adapt query syntax for engines that break on quotes or operators.

    DuckDuckGo's d.js endpoint returns a parsing error / JS challenge when double quotes or
    `site:` operators appear; stripping quotes and rewriting `site:host/path` to `host` keeps
    DDG 100% live while exact-phrase and domain filtering run locally on the fused results.
    """
    if engine != "duckduckgo web":
        return query
    q = query.replace('"', " ")
    q = SITE_EXTRACT_RE.sub(lambda m: m.group(1).split("/", 1)[0], q)
    return " ".join(q.split())
RECENCY_QUERY = re.compile(
    r"\b(?:current|currently|latest|most recent|today|right now|202[4-9]|this year|still|as of 202\d)\b",
    re.I,
)
RECENT_YEAR_RE = re.compile(r"\b202[5-9]\b")
SITE_OP = re.compile(r"\b(?:site|inurl|intitle|filetype):", re.I)
CODE_QUERY = re.compile(r"(?:traceback|::|=>|\{[^{}]*;)", re.I)
WORD_TOKEN = re.compile(r"[^\W_](?:[^\W_]|['’-])*[^\W_]|[^\W_]{2,}", re.U)
# duckduckgo web's d.js parser breaks on site: queries; skip it for those rather than benching it.
SITE_UNSUPPORTED = frozenset(("duckduckgo web",))
REFUSAL_ERR = re.compile(r"too many requests|captcha|access denied|suspended|403|429", re.I)
CLAUSE_SPLIT = re.compile(
    r"(?:,\s+and\s+|\s+and\s+(?:whose|who|which|her|his|its|the\s+(?:same|second|first|last))"
    r"|\s+(?:prior\s+to|before|after|when|where|during|whose)\s+|[;.?]\s+)",
    re.I,
)
QUESTION_FILLER = frozenset((
    "what", "which", "who", "whom", "whose", "where", "when", "why", "how",
    "name", "tell", "give", "find", "list", "please", "according", "based",
    "would", "could", "should", "future", "called", "known",
))


class SearchError(Exception):
    def __init__(self, message: str, kind: str = "backend_error"):
        super().__init__(message)
        self.kind = kind


def iso_date(value) -> str | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            return None
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).isoformat(timespec="seconds")
    except ValueError:
        return text[:40]


def result(url: str, title: str, snippet: str, backend: str, engines: list[str], published, publisher: str | None = None) -> dict | None:
    try:
        canon = normalize(url)
    except URLRejected:
        return None
    return {
        **({"publisher": publisher} if publisher else {}),
        "url": url,
        "canonical_url": canon,
        "title": (title or "").strip(),
        "snippet": (snippet or "").strip(),
        "source": host_of(canon).removeprefix("www."),
        "published_at": iso_date(published),
        "backend": backend,
        "engines": engines,
    }


def _ranked_keywords(text: str, limit: int, skip: frozenset[str], *, relaxed: bool = False) -> list[str]:
    """Select the most salient distinct words, breaking ties and rendering in input order."""
    seen: set[str] = set()
    scored = []
    min_length = 3 if relaxed else 2
    for idx, word in enumerate(WORD_TOKEN.findall(text)):
        key = word.lower().strip("'’-")
        if len(key) < min_length or key in content.STOP or key in skip or key in seen:
            continue
        seen.add(key)
        capital = word[0].isupper() and idx > 0
        numeric = any(c.isdigit() for c in word)
        if relaxed:
            score = 3 * capital + 2 * numeric + (len(key) >= 6) + (len(key) >= 8)
        else:
            score = 2 if capital or numeric else int(len(key) >= 6)
        scored.append((-score, idx, word))
    if relaxed and len(scored) < 2:
        return []
    chosen = sorted(scored)[:limit]
    return [word for _, _, word in sorted(chosen, key=lambda item: item[1])]


def _keywords(text: str, limit: int = 9) -> str:
    """Distill a verbose natural-language sentence into compact search keywords across any script,
    keeping proper nouns, quoted phrases, numbers and rare words."""
    quoted = re.findall(r'"([^"]{2,60})"', text)
    keep: list[str] = []
    seen: set[str] = set()
    for q in quoted:
        ql = q.lower()
        if ql not in seen:
            seen.add(ql)
            keep.append(f'"{q}"')
    keep.extend(_ranked_keywords(text, max(1, limit - len(keep)), QUESTION_FILLER | seen))
    return " ".join(keep)


def distill_queries(query: str) -> list[str]:
    """For natural-language or multi-clause questions (>=9 words), return 1-2 compact backup
    keyword queries. Short, operator (site:/inurl:/filetype:) and code/stack-trace queries return []."""
    if SITE_OP.search(query) or CODE_QUERY.search(query):
        return []
    words = query.split()
    if len(words) < 9:
        return []
    extras: list[str] = []
    seen = {" ".join(query.lower().split())}
    if len(words) >= 12:
        clauses = [c.strip() for c in CLAUSE_SPLIT.split(query) if len(c.strip().split()) >= 3]
        if len(clauses) >= 2:
            for c in clauses[:2]:
                kw = _keywords(c, limit=8)
                kwn = kw.lower()
                if len(kw.split()) >= 2 and kwn not in seen:
                    seen.add(kwn)
                    extras.append(kw)
    if not extras:
        kw = _keywords(query, limit=9)
        if len(kw.split()) >= 3 and kw.lower() not in seen:
            extras.append(kw)
    return extras[:2]


def _general_queries(query: str) -> list[str]:
    """Keep the original for ranking. Never truncate operators or code to fit an engine."""
    subs = [q for q in distill_queries(query) if len(q) <= GENERAL_QUERY_LIMIT]
    if len(query) <= GENERAL_QUERY_LIMIT or SITE_OP.search(query) or CODE_QUERY.search(query):
        return [query, *subs]

    # Put the whole-question keyword view first so single-engine degradation retains
    # end-of-question terms, while a two-engine pair still splits complementary views.
    # Quoted phrases and unbroken scripts can exceed the limit even after distillation.
    compact = _keywords(query, limit=12)
    if compact and len(compact) <= GENERAL_QUERY_LIMIT and compact not in subs:
        subs.insert(0, compact)
    return subs or [query.strip()[:GENERAL_QUERY_LIMIT].strip()]


def backfill_publication(old: dict, row: dict) -> None:
    for key in ("published_at", "publisher"):
        if not old.get(key) and row.get(key):
            old[key] = row[key]


def merge_rrf(rows: list[dict], k: int = 60, query: str | None = None, objective: str | None = None) -> list[dict]:
    """Merge and rank results across engines with Reciprocal Rank Fusion + optional lexical
    query-term coverage, script/language alignment, and recency boosts.

    URLs corroborated by multiple independent engines rise to the top while single-engine
    ordering is preserved verbatim when `query` and `objective` are omitted.
    """
    if query:
        rows = scoped(rows, SiteScope.parse(query))
    if len(rows) <= 1:
        return rows
    per_engine_rank: defaultdict[str, int] = defaultdict(int)
    scores: defaultdict[str, float] = defaultdict(float)
    merged: dict[str, dict] = {}
    for row in rows:
        canon = row["canonical_url"]
        engines = [e for e in (row.get("engines") or []) if e] or [row.get("backend", "")]
        if canon not in merged:
            merged[canon] = {**row, "engines": []}
        else:
            cur = merged[canon]
            backfill_publication(cur, row)
            if len(row.get("snippet") or "") > len(cur.get("snippet") or ""):
                cur["snippet"] = row["snippet"]
            if row.get("excerpts"):
                cur["excerpts"] = list(dict.fromkeys([*(cur.get("excerpts") or []), *row["excerpts"]]))
                cur["excerpt_matched"] = bool(cur.get("excerpt_matched") or row.get("excerpt_matched"))
            if row.get("wiki_coverage", 0.0) > cur.get("wiki_coverage", 0.0):
                cur["wiki_coverage"] = row["wiki_coverage"]
        votes = merged[canon]["engines"]
        for eng in engines:
            if eng in votes:
                continue
            votes.append(eng)
            per_engine_rank[eng] += 1
            scores[canon] += 1.0 / (k + per_engine_rank[eng])
    rank_text = objective or query
    if rank_text:
        q_list = content.tokens(rank_text)
        q_toks = set(q_list)
        if q_toks:
            bigrams = {f"{q_list[i]} {q_list[i + 1]}" for i in range(len(q_list) - 1)}
            alpha_q = [ch for ch in rank_text if ch.isalpha()]
            q_is_latin = bool(alpha_q) and sum(1 for ch in alpha_q if ord(ch) < 0x0250) / len(alpha_q) >= 0.85
            want_recent = bool(RECENCY_QUERY.search(rank_text))
            quoted_phrases = [p.lower().strip() for p in QUOTED_PHRASE_RE.findall(query or rank_text) if len(p.strip()) >= 3]
            site_hosts = [m.group(1).lower().split("/", 1)[0].removeprefix("www.") for m in SITE_EXTRACT_RE.finditer(query or "")]
            for canon, row in merged.items():
                title_raw = row.get("title") or ""
                title_l = title_raw.lower()
                snip_l = (row.get("snippet") or "").lower()
                hay = f"{title_l} {snip_l} {canon.lower()}"
                hay_toks = set(content.tokens(hay))
                title_toks = set(content.tokens(title_l))
                cov = len(q_toks & hay_toks) / len(q_toks)
                tcov = len(q_toks & title_toks) / len(q_toks)
                bg_hit = (sum(1 for bg in bigrams if bg in hay) / len(bigrams)) if bigrams else 0.0
                # Bounded lexical boost (~1 rank-slot equivalent max) keeps RRF consensus primary
                # while lifting pages that actually match the query terms over mismatched rank-1 hits.
                scores[canon] += 0.012 * cov + 0.006 * tcov + 0.006 * bg_hit
                if quoted_phrases:
                    q_hits = sum(1 for ph in quoted_phrases if ph in hay) / len(quoted_phrases)
                    scores[canon] += 0.014 * q_hits
                if site_hosts:
                    rhost = (row.get("source") or "").lower().removeprefix("www.")
                    if any(rhost == sh or rhost.endswith("." + sh) for sh in site_hosts):
                        scores[canon] += 0.020
                # Strongly demote SEO query-echo spam and zero-overlap off-topic engine noise.
                if is_query_echo_spam(row.get("url") or canon, title_raw, query or rank_text):
                    scores[canon] -= 0.15
                elif cov == 0.0 and len(q_toks) >= 3 and not site_hosts:
                    scores[canon] -= 0.025
                # Lightweight script/language alignment: demote non-Latin pages for Latin queries
                # (e.g. Cyrillic pages occasionally mixed in by Yandex on English queries).
                if q_is_latin and title_raw:
                    alpha_t = [ch for ch in title_raw if ch.isalpha()]
                    if len(alpha_t) >= 6 and sum(1 for ch in alpha_t if ord(ch) < 0x0250) / len(alpha_t) < 0.4:
                        scores[canon] -= 0.008
                # Recency boost when query asks about current/recent/2025+ facts.
                if want_recent:
                    pub = row.get("published_at") or ""
                    if pub[:4] >= "2025" or RECENT_YEAR_RE.search(title_raw) or RECENT_YEAR_RE.search(snip_l):
                        scores[canon] += 0.006
    return [merged[c] for c in sorted(merged, key=scores.__getitem__, reverse=True)]


# Multi-term canaries catch an engine silently answering only one of the words.
CANARIES = (
    ("python asyncio semaphore", ("asyncio", "semaphore")),
    ("kubernetes pod disruption budget", ("disruption", "budget")),
)
HEALTHY_RECHECK = 900.0  # seconds between canaries for an engine that passed
BENCH_MIN, BENCH_MAX = 60.0, 900.0  # a failing engine's recheck backs off from 1 to 15 minutes
BACKEND_DOWN_RECHECK = 5.0  # quick retry when SearXNG itself is still booting after restart


class SearXNG:
    def __init__(self, s: Settings, client: httpx.AsyncClient):
        self.s = s
        self.client = client
        self.sem = asyncio.Semaphore(s.search_concurrency)
        self.pace = asyncio.Lock()
        self.next_request = 0.0
        self.quality_lock = asyncio.Lock()
        self.engines = list(dict.fromkeys(e.strip() for e in s.searxng_text_engines.split(",") if e.strip()))
        self.engine_sems: dict[str, asyncio.Semaphore] = {
            e: asyncio.Semaphore(ENGINE_CONCURRENCY.get(e, 1)) for e in self.engines
        }
        self.standby: asyncio.Task | None = None  # the last Yahoo request
        self.engine_next: dict[str, float] = {}  # when an engine's booked requests will have paid off their pacing
        self.soft_errors: dict[str, int] = {}
        self.verdicts: dict[str, dict] = {}  # engine -> its latest canary or live verdict
        self.recheck_at: dict[str, float] = {}  # engine -> loop time its canary is due
        self.strikes: dict[str, int] = {}  # consecutive failures, for the backoff
        self.checked_at: str | None = None
        self._refresh_task: asyncio.Task | None = None

    async def close(self):
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except (asyncio.CancelledError, Exception):
                pass

    def _judge(self, engine: str, verdict: dict, backoff: bool = True):
        """Record a verdict. A failing engine is benched with exponential backoff, so its own
        canary doesn't keep hitting an upstream that is refusing us; the others keep serving."""
        now = asyncio.get_running_loop().time()
        self.verdicts[engine] = verdict
        if verdict["ok"]:
            self.strikes[engine] = 0
            self.soft_errors[engine] = 0
            self.recheck_at[engine] = now + HEALTHY_RECHECK
        elif not backoff:
            self.recheck_at[engine] = now + (BACKEND_DOWN_RECHECK if verdict.get("backend_down") else BENCH_MIN)
        else:
            self.strikes[engine] = self.strikes.get(engine, 0) + 1
            # 2**4 already reaches the 15-minute cap; don't grow an unbounded power.
            self.recheck_at[engine] = now + min(BENCH_MIN * 2 ** min(self.strikes[engine] - 1, 4), BENCH_MAX)

    @property
    def quality_status(self) -> dict:
        engines = {e: self.verdicts[e] for e in self.engines if e in self.verdicts}
        return {
            "ok": any(v["ok"] for v in engines.values()),  # search works while any engine passes
            "engines": engines,
            "benched": sorted(e for e, v in engines.items() if not v["ok"]),
            "checked_at": self.checked_at,
        }

    async def quality(self) -> dict:
        """Check meaning, not HTTP availability. Never bless a failed or empty probe.

        Only engines whose recheck is due are probed, together in one request per canary, each
        judged on its own top three. Refreshes are serialized so agent batches don't stampede.
        """
        loop = asyncio.get_running_loop()
        async with self.quality_lock:
            due = [e for e in self.engines if loop.time() >= self.recheck_at.get(e, 0)]
            if due:
                for engine, (verdict, backoff) in (await self._canary(due)).items():
                    self._judge(engine, verdict, backoff)
                self.checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            return self.quality_status

    async def _quality_for_search(self) -> dict:
        """Return vetted engine status without stalling live queries on background rechecks.

        Cold start (no verdicts yet) or total outage (zero healthy engines) blocks on quality() so
        no unvetted engine ever serves a query. Once at least one engine is healthy, due rechecks
        run in the background instead of adding 4-16s to a live search.
        """
        if not self.verdicts or not any(v["ok"] for v in self.verdicts.values()):
            return await self.quality()
        now = asyncio.get_running_loop().time()
        if any(now >= self.recheck_at.get(e, 0) for e in self.engines):
            if self._refresh_task is None or self._refresh_task.done():
                task = asyncio.create_task(self.quality())
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                self._refresh_task = task
        return self.quality_status

    async def _canary(self, engines: list[str]) -> dict[str, tuple[dict, bool]]:
        hits = dict.fromkeys(engines, 3)
        failed: dict[str, list[str]] = {}
        for query, terms in CANARIES:
            pending = [e for e in engines if e not in failed]
            if not pending:
                break
            try:
                rows, unresponsive = await self._search(
                    query, news=False, time_range=None, language="en-US", engines=pending,
                )
            except SearchError as e:
                # A failed canary request says nothing about an upstream's quality: retry soon,
                # without backoff. Only an allowlist violation warrants quarantine here.
                bad = e.kind == "untrusted_engine"
                verdict = {"ok": False, "errors": [str(e)], "quarantined": bad, "backend_down": e.kind == "backend_down"}
                return {**{x: (dict(verdict), bad) for x in pending},
                        **{x: ({"ok": False, "hits": hits[x], "errors": failed[x]}, True) for x in failed}}
            for u in unresponsive:
                name = u.split(":", 1)[0].strip()
                if name in pending:
                    failed.setdefault(name, []).append(u)
            for engine in pending:
                own = [r for r in rows if engine in r["engines"]][:3]
                hits[engine] = min(hits[engine], sum(
                    all(term in " ".join((r["title"], r["snippet"], r["url"])).lower() for term in terms)
                    for r in own
                ))
                if hits[engine] < 2 and engine not in failed:
                    failed[engine] = [f"irrelevant results: query terms missing for {query!r}"]
        return {e: ({"ok": e not in failed, "hits": hits[e], "errors": failed.get(e, [])}, True) for e in engines}

    def _pick_engines(self, healthy: list[str], query: str, exclude: set[str] | None = None, limit: int = 2) -> list[str]:
        """Pick up to `limit` healthy engines from distinct upstream families, soonest-ready first."""
        skip = exclude or set()
        cands = [e for e in healthy if e not in skip]
        if SITE_OP.search(query):
            filtered = [e for e in cands if e not in SITE_UNSUPPORTED]
            if filtered:
                cands = filtered
        if len(cands) <= limit:
            return cands
        order = {e: i for i, e in enumerate(self.engines)}
        ranked = sorted(cands, key=lambda e: (self._wait(e), order.get(e, 999)))
        chosen: list[str] = []
        families: set[str] = set()
        for e in ranked:
            fam = ENGINE_FAMILY.get(e, e)
            if fam in families:
                continue
            chosen.append(e)
            families.add(fam)
            if len(chosen) >= limit:
                return chosen
        for e in ranked:
            if e not in chosen:
                chosen.append(e)
                if len(chosen) >= limit:
                    break
        return chosen

    def _pace(self, engine: str) -> float:
        return self.s.search_interval * ENGINE_PACE_SCALE.get(engine, 1.0)

    def _wait(self, engine: str) -> float:
        """Seconds until this engine could start one more request."""
        credit = (ENGINE_BURST.get(engine, 1) - 1) * self._pace(engine)
        return max(0.0, self.engine_next.get(engine, 0.0) - credit - asyncio.get_running_loop().time())

    def _book(self, engine: str) -> float:
        """Take the engine's next start and return the wait for it, so that searches arriving together see each other."""
        wait = self._wait(engine)
        self.engine_next[engine] = max(self.engine_next.get(engine, 0.0), asyncio.get_running_loop().time()) + self._pace(engine)
        return wait

    def _yahoo_free(self) -> bool:
        """Whether a request could start now. A standby task that hasn't reached the slot yet counts as busy."""
        sem = self.engine_sems.get("yahoo")
        return (self.verdicts["yahoo"]["ok"] and not (sem and sem.locked()) and (self.standby is None or self.standby.done())
                and self._wait("yahoo") == 0)

    async def _run_engines(self, query: str, chosen: list[str], *, time_range: str | None, language: str | None, page: int, wait: float | None = None) -> tuple[list[dict], list[str]]:
        """Wait for the booked start and a concurrency slot, query SearXNG, and update verdicts."""
        if wait is None:
            wait = max(self._book(e) for e in chosen)
        if wait > 0:
            try:
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                for e in chosen:  # never sent, so give the starts back
                    self.engine_next[e] -= self._pace(e)
                raise
        async with AsyncExitStack() as stack:
            for e in sorted(chosen):
                await stack.enter_async_context(self.engine_sems.setdefault(e, asyncio.Semaphore(ENGINE_CONCURRENCY.get(e, 1))))
            active = [e for e in chosen if self.verdicts.get(e, {}).get("ok")]
            benched_now = [
                f"{e}: quarantined: {'; '.join(self.verdicts[e].get('errors', []))}"
                for e in chosen if e not in active and e in self.verdicts
            ]
            if not active:
                return [], benched_now
            eff_query = sanitize_query_for_engine(query, active[0]) if len(active) == 1 else query
            rows, unresponsive = await self._search(
                eff_query, news=False, time_range=time_range, language=language, page=page, engines=active, paced=False,
            )
            # Refusals (CAPTCHA, 429, access denied) bench an engine immediately so queued work
            # skips it. One-off soft errors (parsing error, timeout) require two consecutive hits.
            for engine in active:
                # Concurrent failures from the same outage are one bench, not
                # repeated failed rechecks. Still report each request's errors.
                if not self.verdicts[engine]["ok"]:
                    continue
                failures = [u for u in unresponsive if u.split(":", 1)[0].strip() == engine]
                if failures:
                    if any(REFUSAL_ERR.search(f) for f in failures):
                        self._judge(engine, {"ok": False, "errors": failures})
                    else:
                        self.soft_errors[engine] = self.soft_errors.get(engine, 0) + 1
                        if self.soft_errors[engine] >= 2:
                            self._judge(engine, {"ok": False, "errors": failures})
                else:
                    self.soft_errors[engine] = 0
            return rows, benched_now + unresponsive

    async def search(
        self,
        query: str,
        *,
        news: bool,
        time_range: str | None,
        language: str | None,
        page: int = 1,
        objective: str | None = None,
        on_batch=None,
    ) -> tuple[list[dict], list[str]]:
        if news:
            rows, err = await self._search(query, news=True, time_range=time_range, language=language, page=page)
            rows = scoped(rows, SiteScope.parse(query))
            if len(rows) < 4 and (subs := distill_queries(query)):
                more, more_err = await self._search(subs[0], news=True, time_range=time_range, language=language, page=page)
                rows = merge_rrf([*rows, *more], query=query, objective=objective)
                err = [*err, *more_err]
            elif len(rows) > 1:
                rows = merge_rrf(rows, query=query, objective=objective)
            return rows, err
        return await self._general_search(
            query, time_range=time_range, language=language, page=page, objective=objective, on_batch=on_batch,
        )

    async def _general_search(
        self,
        query: str,
        *,
        time_range: str | None,
        language: str | None,
        page: int,
        objective: str | None = None,
        on_batch=None,
    ) -> tuple[list[dict], list[str]]:
        quality = await self._quality_for_search()
        healthy = [e for e, v in quality["engines"].items() if v["ok"]]
        errors = [f"{e}: {'quarantined' if v.get('quarantined', True) else 'canary failed'}: {'; '.join(v['errors'])}"
                  for e, v in quality["engines"].items() if not v["ok"]]
        if not healthy:
            return [], errors or ["search: no general engines configured"]

        variants = _general_queries(query)
        primary_query = variants[0]
        # Structured queries must retain their syntax. Skip incompatible engines without
        # treating an input limitation as a failed health check.
        if len(primary_query) > GENERAL_QUERY_LIMIT:
            healthy = [e for e in healthy if e not in QUERY_LIMITS or len(primary_query) <= QUERY_LIMITS[e]]
            if not healthy:
                return [], errors + ["search: query too long for configured engines"]
        # Yahoo allows one request every 2 s. It joins a search as an optional third voice, or fills a
        # vacancy, only when it can start now. Nothing queues for it while two other families can serve.
        standby = "yahoo" in healthy
        primary_pool = [e for e in healthy if e != "yahoo"]
        if not SITE_OP.search(query) and len({ENGINE_FAMILY.get(e, e) for e in primary_pool}) >= 2:
            healthy = primary_pool
            errors = [err for err in errors if not err.startswith("yahoo:")]
        elif standby and not self._yahoo_free() and "duckduckgo web" in healthy and len(healthy) > 2:
            healthy.remove("yahoo")  # DuckDuckGo, asked for the bare domain, stands in on a site: query
        chosen = self._pick_engines(healthy, query)
        soonest = min(chosen, key=self._wait)
        if (queue := self._wait(soonest)) > MAX_QUEUE_SECONDS:
            return [], errors + [f"search: {queue:.0f} s of searches are already queued"]
        chosen = [e for e in chosen if e == soonest or self._wait(e) <= SPLIT_SECONDS]
        tried = set(chosen)
        primary_queries = [primary_query] * len(chosen)
        sub_queries = variants[1:]
        if primary_query != query and len(chosen) == 2 and sub_queries:
            primary_queries[1] = sub_queries.pop(0)

        # Request engines independently: one slow engine must not hold the entire
        # SearXNG response, and only DDG should receive a sanitized query.
        scope = SiteScope.parse(query)

        def launch(q, engine):
            return asyncio.create_task(self._run_engines(
                q, [engine], time_range=time_range, language=language, page=page, wait=self._book(engine)))

        tasks = [launch(q, e) for e, q in zip(chosen, primary_queries, strict=True)]
        # On `site:` queries where only 1 non-DDG engine was picked (e.g. yandex), fire a companion
        # sanitized domain query on `duckduckgo web` when healthy so English/US recall stays high.
        if SITE_OP.search(query) and len(chosen) == 1 and "duckduckgo web" in healthy and "duckduckgo web" not in chosen:
            ddg_q = sanitize_query_for_engine(query, "duckduckgo web")
            if ddg_q and ddg_q != query:
                tried.add("duckduckgo web")
                tasks.append(launch(ddg_q, "duckduckgo web"))
        primary = set(tasks)
        extra = None
        if standby and "yahoo" not in tried and self._yahoo_free():
            tried.add("yahoo")
            extra = self.standby = launch(primary_query, "yahoo")
            tasks.append(extra)
        used_for_subs = set(tried)
        for sq in sub_queries:
            # Only fire optional distilled sub-queries on an engine that isn't mid-cooldown, so
            # pacing waits on a companion engine never stall primary query latency.
            avail = [e for e in healthy if e not in used_for_subs and self._wait(e) <= 0.35]
            if not avail:
                break
            sub_eng = self._pick_engines(avail, sq, limit=1)
            used_for_subs.update(sub_eng)
            tasks.append(launch(sq, sub_eng[0]))

        pending = set(tasks)
        deadline = None
        loop = asyncio.get_running_loop()
        batches = {}
        primary_urls = set()
        backend_errors = []
        try:
            while pending:
                wait = None if deadline is None else max(0, deadline - loop.time())
                done, pending = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
                for task in tasks:
                    if task not in done:
                        continue
                    try:
                        batch, failures = task.result()
                    except SearchError as exc:
                        if exc.kind != "backend_down":
                            raise
                        backend_errors.append(exc)
                        if len(backend_errors) == len(tasks):
                            raise backend_errors[0]
                        batch, failures = [], [f"searxng: {exc}"]
                    else:
                        # An engine that fails or is benched mid-search leaves the same vacancy. A Yahoo
                        # request already running takes its place. Otherwise start one only when Yahoo is
                        # free now, so its long pacing never delays the answer.
                        if task in primary and failures and not batch and standby:
                            if "yahoo" not in tried and self._yahoo_free():
                                tried.add("yahoo")
                                extra = self.standby = launch(primary_query, "yahoo")
                                tasks.append(extra)
                                pending.add(extra)
                            if extra:
                                primary.add(extra)
                    batch = scoped(batch, scope)
                    batches[task] = (batch, failures)
                    clean = clean_rows(batch, query)
                    if task in primary and clean and len(primary_urls) < 6:
                        # A sparse first batch still needs its companion and recovery wave.
                        primary_urls.update(r["canonical_url"] for r in clean)
                        cut = loop.time() + (STRAGGLER_SECONDS if len(primary_urls) >= 6 else SPARSE_SECONDS)
                        deadline = cut if deadline is None else min(deadline, cut)
                    if clean and on_batch is not None:
                        on_batch(clean)
                if len(primary_urls) >= 6 and not primary & pending:
                    deadline = min(deadline, loop.time() + EXTRA_SECONDS)
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        # Stable tie-breaking regardless of completion order. Preserve raw DDG rows
        # so spam-heavy batches can trigger the existing second-page recovery.
        rows = [r for task in tasks if task in batches for r in batches[task][0]]
        live_err = [u for task in tasks if task in batches for u in batches[task][1]]
        if pending:
            # Intentional cutoff, not an engine failure. Don't re-launch the straggler.
            return merge_rrf(rows, query=query, objective=objective), errors + live_err

        await self._recover_sparse(
            query, chosen, rows, live_err, scope, time_range, language, page, deadline, on_batch,
            engine_queries=dict(zip(chosen, primary_queries, strict=True)),
        )

        # Hedge/fallback: if the primary pair returned nothing, was sparse after an error, or
        # collapsed to a single engine (e.g. one engine silently returned 0 rows) and another
        # healthy engine remains, try it so results stay multi-engine corroborated.
        active_engines = {e for r in rows for e in (r.get("engines") or []) if e}
        single_engine_collapse = len(chosen) >= 2 and len(active_engines) < 2
        if not rows or (live_err and len(rows) < 3) or single_engine_collapse:
            still_healthy = [e for e in healthy if self.verdicts.get(e, {}).get("ok") and e not in tried]
            busy = [e for e in still_healthy if self._wait(e) > SPLIT_SECONDS]  # a long queue is no rescue
            if busy and not rows:  # or the caller would take nothing found for nothing there
                live_err = [*live_err, *(f"{e}: not asked, its queue is too long" for e in busy)]
            backup = self._pick_engines([e for e in still_healthy if e not in busy], query, limit=1 if rows else 2)
            if backup:
                fallback_q = sub_queries[0] if (not rows and sub_queries) else primary_query
                try:
                    async with asyncio.timeout_at(deadline):
                        more_rows, more_err = await self._run_engines(
                            fallback_q, backup, time_range=time_range, language=language, page=page,
                        )
                except TimeoutError:
                    if deadline is None:
                        raise
                    more_rows, more_err = [], []
                more_rows = scoped(more_rows, scope)
                rows = [*rows, *more_rows]
                live_err = [*live_err, *more_err]
                if on_batch is not None and more_rows:
                    on_batch(more_rows)

        return merge_rrf(rows, query=query, objective=objective), errors + live_err

    async def _recover_sparse(
        self, query, chosen, rows, live_err, scope, time_range, language, page, deadline, on_batch,
        *, engine_queries: dict[str, str] | None = None,
    ):
        loop = asyncio.get_running_loop()
        def count_engine(batch, engine):
            return sum(engine in (r.get("engines") or []) for r in batch)

        eq = engine_queries or {}
        # Recover sparse quoted searches and DDG batches dominated by spam.
        clean = clean_rows(rows, query)
        recovery_tasks: list[asyncio.Task] = []
        yandex_q = eq.get("yandex", query)
        if '"' in yandex_q and "yandex" in chosen and count_engine(clean, "yandex") < 3 and self.verdicts.get("yandex", {}).get("ok"):
            relaxed_q = " ".join(yandex_q.replace('"', " ").split())
            if relaxed_q and relaxed_q != yandex_q:
                recovery_tasks.append(asyncio.create_task(
                    self._run_engines(relaxed_q, ["yandex"], time_range=time_range, language=language, page=page)
                ))
        ddg_q = eq.get("duckduckgo web", query)
        if (
            "duckduckgo web" in chosen
            and count_engine(rows, "duckduckgo web") >= 6
            and count_engine(clean, "duckduckgo web") <= 5
            and page == 1
            and self.verdicts.get("duckduckgo web", {}).get("ok")
        ):
            # Page 2 on DDG reuses SearXNG's cached next-page URL (~300ms) to pull real hits buried under spam.
            recovery_tasks.append(asyncio.create_task(
                self._run_engines(ddg_q, ["duckduckgo web"], time_range=time_range, language=language, page=2)
            ))
        if not recovery_tasks:
            return
        try:
            remaining = 0.75 if deadline is None else min(0.75, max(0, deadline - loop.time()))
            await asyncio.wait(recovery_tasks, timeout=remaining)
        finally:
            for task in recovery_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*recovery_tasks, return_exceptions=True)

        # Keep finished siblings in submission order, with the primary wave's error policy.
        for task in recovery_tasks:
            if task.cancelled():
                continue
            try:
                batch, failures = task.result()
            except SearchError as exc:
                if exc.kind != "backend_down":
                    raise
                live_err.append(f"searxng: {exc}")
                continue
            clean = clean_rows(scoped(batch, scope), query)
            rows.extend(clean)
            live_err.extend(failures)
            if on_batch is not None and clean:
                on_batch(clean)


    async def _search(self, query: str, *, news: bool, time_range: str | None, language: str | None, page: int = 1, engines: list[str] | None = None, paced: bool = True) -> tuple[list[dict], list[str]]:
        params = {"q": query, "format": "json", "pageno": page}
        if engines is not None:
            # SearXNG unions categories and engines, rather than intersecting them.
            # Sending both would silently re-enable the untrusted default engines.
            params["engines"] = ",".join(engines)
        else:
            params["categories"] = "news" if news else "general"
        if time_range in TIME_RANGES:
            params["time_range"] = time_range
        if language:
            params["language"] = language
        async with self.sem:
            if paced and self.s.search_interval > 0:
                async with self.pace:
                    loop = asyncio.get_running_loop()
                    await asyncio.sleep(max(0, self.next_request - loop.time()))
                    self.next_request = loop.time() + self.s.search_interval
            try:
                r = await self.client.get(f"{self.s.searxng_url}/search", params=params, timeout=self.s.search_timeout + 2)
            except httpx.HTTPError as e:
                raise SearchError(f"searxng unreachable: {type(e).__name__}", "backend_down") from None
        if r.status_code != 200:
            raise SearchError(f"searxng HTTP {r.status_code}", "backend_down" if r.status_code >= 500 else "backend_error")
        try:
            data = encodable(r.json())
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise ValueError("missing results list")
        except ValueError:
            raise SearchError("searxng returned malformed search data") from None
        out = []
        for item in data.get("results", []):
            sources = item.get("engines") or [item.get("engine", "")]
            if engines is not None and not set(sources).issubset(engines):
                raise SearchError("searxng ignored the requested engine allowlist", "untrusted_engine")
            res = result(
                item.get("url", ""),
                item.get("title", ""),
                item.get("content", ""),
                "searxng",
                sources,
                item.get("publishedDate") or item.get("pubdate"),
            )
            if res:
                out.append(res)
        unresponsive = [f"{e}: {why}" for e, why in data.get("unresponsive_engines", [])]
        return out, unresponsive


def backends(spec: str, category: str) -> list[str]:
    """Validated explicit DDGS backend list. DDGS silently treats unknown names as `auto`, so a
    typo here would quietly fan out to every engine; fail at startup instead."""
    names = [b.strip() for b in spec.split(",") if b.strip()]
    unknown = [b for b in names if b not in ENGINES[category]]
    if unknown or not names or "auto" in names:
        raise ValueError(f"DDGS {category} backends must be an explicit list from {sorted(ENGINES[category])}; got {spec!r}")
    return names


class DDGSearch:
    def __init__(self, s: Settings):
        self.s = s
        self.news_backends = backends(s.ddgs_news_backends, "news")
        self.sem = asyncio.Semaphore(1)
        self.cooldown_until = 0.0

    def plan(self, skip: set[str]) -> list[str]:
        """Backends to try, minus engines SearXNG just reported refusing us: the same upstream
        would refuse us again through another path."""
        return [b for b in self.news_backends if b not in skip]

    def _run(self, query: str, time_range: str | None, region: str, max_results: int, names: list[str]) -> list[dict]:
        ddgs = DDGS(proxy=self.s.egress_proxy or None, timeout=int(self.s.search_timeout))
        return ddgs.news(
            query,
            region=region,
            safesearch="moderate",
            timelimit=TIME_RANGES.get(time_range or ""),
            max_results=max_results,
            backend=",".join(names),
        )

    async def search(self, query: str, *, time_range: str | None, region: str, max_results: int, names: list[str]) -> list[dict]:
        loop = asyncio.get_running_loop()
        async with self.sem:
            if loop.time() < self.cooldown_until:
                raise SearchError(f"ddgs cooling down for {self.cooldown_until - loop.time():.0f}s after a rate limit", "rate_limited")
            try:
                rows = await asyncio.wait_for(
                    asyncio.to_thread(self._run, query, time_range, region, max_results, names),
                    timeout=self.s.search_timeout * 2,
                )
            except (asyncio.TimeoutError, TimeoutException):
                raise SearchError("ddgs timed out", "timeout") from None
            except RatelimitException as e:
                self.cooldown_until = loop.time() + self.s.ddgs_cooldown
                raise SearchError(f"ddgs rate limited: {str(e)[:120]}", "rate_limited") from None
            except Exception as e:
                # DDGS also raises "No results found" when its backends fail or
                # return a challenge. That is not evidence of an empty search.
                raise SearchError(f"ddgs: {str(e)[:200]}") from None
        out = []
        for row in rows:
            res = result(
                row.get("href") or row.get("url", ""),
                row.get("title", ""),
                row.get("body", ""),
                "ddgs",
                names,
                row.get("date"),
                row.get("source"),
            )
            if res:
                out.append(res)
        return scoped(out, SiteScope.parse(query))
