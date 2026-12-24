"""Tests for search parallelism/hedging/RRF, fast HTML extraction, meta-refresh, rewrites and robots dedup."""

import asyncio
import json
import time
from dataclasses import replace

import httpx2 as httpx
import pytest

from retrieval import content, sources
from retrieval.config import Settings
from retrieval.net import Response
from retrieval.search import SearXNG, merge_rrf
from retrieval.service import Service


def _rows(engine: str, urls: list[str], title: str = "Result", snippet: str = "Snippet"):
    return [{"url": u, "title": title, "content": snippet, "engines": [engine]} for u in urls]


def test_rrf_boosts_multi_engine_consensus_and_preserves_single_engine_order():
    from retrieval.search import result
    rows = [
        result("https://a.example/1", "A1", "s", "searxng", ["yahoo"], None),
        result("https://shared.example/x", "Shared", "short", "searxng", ["yahoo"], None),
        result("https://b.example/1", "B1", "s", "searxng", ["yandex"], None),
        result("https://shared.example/x", "Shared", "longer descriptive snippet", "searxng", ["yandex"], "2026-12-01"),
    ]
    ranked = merge_rrf(rows)
    assert ranked[0]["canonical_url"] == "https://shared.example/x"
    assert ranked[0]["engines"] == ["yahoo", "yandex"]
    assert ranked[0]["published_at"].startswith("2026-12-01")
    assert "longer" in ranked[0]["snippet"]


def test_site_query_skips_ddg_web_and_hedges_on_empty_primary():
    async def run():
        seen = []

        def respond(request):
            engines = request.url.params["engines"].split(",")
            q = request.url.params["q"]
            seen.append((q, tuple(engines)))
            if q in ("python asyncio semaphore", "kubernetes pod disruption budget"):
                return httpx.Response(200, json={
                    "results": [r for e in engines for r in _rows(e, [f"https://{e}.example/{i}" for i in range(3)], q, q)],
                    "unresponsive_engines": [],
                })
            # Primary pair returns empty for the site: query; hedge pair answers.
            if "brave" in engines:
                return httpx.Response(200, json={"results": _rows("brave", ["https://ag.ny.gov/breach"], "AG Breach"), "unresponsive_engines": []})
            return httpx.Response(200, json={"results": [], "unresponsive_engines": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            s = SearXNG(Settings(searxng_text_engines="yahoo,yandex,brave,duckduckgo web", search_interval=0), client)
            rows, errs = await s.search("site:ag.ny.gov breach", news=False, time_range=None, language="en-US")
            assert rows and rows[0]["url"] == "https://ag.ny.gov/breach"
            assert not errs
            query_calls = [engs for q, engs in seen if q.startswith("site:")]
            assert query_calls == [("yahoo",), ("yandex",), ("brave",)]
            assert all("duckduckgo web" not in engs for engs in query_calls)

    asyncio.run(run())


def test_long_questions_split_across_engines_without_poisoning_health():
    from retrieval.search import distill_queries

    question = (
        "Which inventor first demonstrated a working electric telegraph? "
        + "The experiment used copper wire and a battery. " * 10
        + "Where did the Royal Society publish the results?"
    )

    async def run():
        requests = []

        def respond(request):
            engine = request.url.params["engines"]
            q = request.url.params["q"]
            requests.append((engine, q))
            assert len(q) <= 400
            return httpx.Response(200, json={"results": _rows(engine, [f"https://example.org/{len(requests)}"])})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            s = SearXNG(Settings(searxng_text_engines="yandex,duckduckgo web", search_interval=0), client)
            for e in s.engines:
                s._judge(e, {"ok": True})
            for _ in range(2):
                rows, errors = await s.search(question, news=False, time_range=None, language="en-US")
                assert len(rows) == 2 and not errors and not s.quality_status["benched"]
            assert len(requests) == 4
            queries = dict(requests)
            assert "Royal Society" in queries["yandex"]
            assert queries["duckduckgo web"] == distill_queries(question)[0]

    asyncio.run(run())


def test_general_query_bounds_and_literal_syntax():
    from retrieval.search import _general_queries

    for q in ["a" * 400, "site:example.org " + "long term " * 55, "std::vector " * 50]:
        assert _general_queries(q)[0] == q
    for q in ["文章" * 300, "and " * 125, " ".join(f'"quoted passage {i}"' for i in range(40)), " " * 405 + "!!!"]:
        assert all(0 < len(v) <= 400 for v in _general_queries(q))
    assert _general_queries("文章" * 300) == ["文章" * 200]
    assert _general_queries(" " * 405 + "!!!") == ["!!!"]


def test_split_long_query_recovery_uses_per_engine_queries():
    question = (
        'Which inventor demonstrated "electric telegraph" in 1837? '
        + "The experiment used copper wire and a battery. " * 10
        + "Where did the Royal Society publish the results?"
    )

    async def run():
        calls = []

        def respond(request):
            engine = request.url.params["engines"]
            q = request.url.params["q"]
            pageno = int(request.url.params.get("pageno", "1"))
            calls.append((engine, pageno, q))
            if engine == "yandex" and '"' in q:
                return httpx.Response(200, json={"results": []})
            if engine == "duckduckgo web" and pageno == 1:
                spam = [
                    {"url": f"https://spam{i}.example/search?q=electric%20telegraph%20copper%20wire", "title": "Search", "content": "", "engine": engine}
                    for i in range(6)
                ]
                return httpx.Response(200, json={"results": spam})
            return httpx.Response(200, json={"results": _rows(engine, [f"https://clean.example/{engine}/{pageno}"])})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            # Order yandex first so DDG web is chosen[1] (runs variants[1]), while yandex runs variants[0] (quoted).
            s = SearXNG(Settings(searxng_text_engines="yandex,duckduckgo web", search_interval=0), client)
            for e in s.engines:
                s._judge(e, {"ok": True})
            rows, errors = await s.search(question, news=False, time_range=None, language="en-US")
            assert not errors and any("clean.example/duckduckgo web/2" in r["url"] for r in rows)
            ddg_p1 = next(q for e, p, q in calls if e == "duckduckgo web" and p == 1)
            ddg_p2 = next(q for e, p, q in calls if e == "duckduckgo web" and p == 2)
            assert ddg_p2 == ddg_p1
            yandex_p1 = next(q for e, p, q in calls if e == "yandex" and '"' in q)
            yandex_relaxed = next(q for e, p, q in calls if e == "yandex" and '"' not in q)
            assert yandex_relaxed == " ".join(yandex_p1.replace('"', " ").split())

    asyncio.run(run())


def test_overlong_structured_query_skips_incompatible_engines_without_benching():
    async def run():
        calls = []

        def respond(request):
            engine = request.url.params["engines"]
            calls.append((engine, request.url.params["q"]))
            return httpx.Response(200, json={"results": _rows(engine, ["https://example.org/hit", "https://bad.org/"])})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            s = SearXNG(Settings(searxng_text_engines="yahoo,yandex,duckduckgo web", search_interval=0), client)
            for e in s.engines:
                s._judge(e, {"ok": True})
            scoped = "site:example.org " + "ancient civilization " * 30
            rows, errors = await s.search(scoped, news=False, time_range=None, language=None)
            assert calls == [("yahoo", scoped)]
            assert not errors and [r["url"] for r in rows] == ["https://example.org/hit"]
            s._judge("yahoo", {"ok": False, "errors": ["timeout"]})
            rows, errors = await s.search(scoped, news=False, time_range=None, language=None)
            assert not rows and any("query too long" in err for err in errors)
            assert s.quality_status["benched"] == ["yahoo"]

    asyncio.run(run())


def test_soft_error_tolerates_single_glitch_before_benching():
    async def run():
        n = 0

        def respond(request):
            nonlocal n
            engines = request.url.params["engines"].split(",")
            q = request.url.params["q"]
            if q in ("python asyncio semaphore", "kubernetes pod disruption budget"):
                return httpx.Response(200, json={
                    "results": [r for e in engines for r in _rows(e, [f"https://{e}.example/{i}" for i in range(3)], q, q)],
                    "unresponsive_engines": [],
                })
            n += 1
            return httpx.Response(200, json={
                "results": _rows("yandex", ["https://example.com/1"]) if "yandex" in engines else [],
                "unresponsive_engines": [["yahoo", "parsing error"]] if "yahoo" in engines else [],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            s = SearXNG(Settings(searxng_text_engines="yahoo,yandex", search_interval=0), client)
            await s.search("q1", news=False, time_range=None, language="en-US")
            assert s.quality_status["benched"] == [], "single parsing error must not bench immediately"
            await s.search("q2", news=False, time_range=None, language="en-US")
            assert s.quality_status["benched"] == ["yahoo"], "two consecutive soft errors bench the engine"

    asyncio.run(run())


def test_background_canary_refresh_does_not_block_live_search():
    async def run():
        canary_started = asyncio.Event()
        release_canary = asyncio.Event()
        real_calls = []

        async def respond(request):
            q = request.url.params["q"]
            engines = request.url.params["engines"].split(",")
            if q == "python asyncio semaphore" and real_calls:
                canary_started.set()
                await release_canary.wait()
            elif q not in ("python asyncio semaphore", "kubernetes pod disruption budget"):
                real_calls.append(q)
            return httpx.Response(200, json={
                "results": [r for e in engines for r in _rows(e, [f"https://{e}.example/{i}" for i in range(3)], q, q)],
                "unresponsive_engines": [],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            s = SearXNG(Settings(searxng_text_engines="yahoo", search_interval=0), client)
            await s.search("first", news=False, time_range=None, language="en-US")
            s.recheck_at["yahoo"] = 0  # mark stale
            # Live search must return immediately while canary refreshes in the background.
            rows, _ = await asyncio.wait_for(s.search("second", news=False, time_range=None, language="en-US"), timeout=1.0)
            assert len(rows) == 3
            await asyncio.wait_for(canary_started.wait(), timeout=1.0)
            release_canary.set()
            await s.close()

    asyncio.run(run())


def test_search_cache_normalizes_query_and_shares_across_max_results(tmp_path):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", search_interval=0))
        calls = 0

        async def fake_search(q, **kw):
            nonlocal calls
            calls += 1
            from retrieval.search import result
            return [result(f"https://example.com/{i}", f"T{i}", f"S{i}", "searxng", ["yahoo"], None) for i in range(10)], []

        svc.searxng.search = fake_search
        try:
            a = (await svc.search(["  SQLite  WAL mode "], max_results=3))["queries"][0]
            b = (await svc.search(["sqlite wal mode"], max_results=7))["queries"][0]
            assert calls == 1
            assert not a["cached"] and b["cached"]
            assert len(a["results"]) == 3 and len(b["results"]) == 7
            assert b["query"] == "sqlite wal mode"
        finally:
            await svc.close()

    asyncio.run(run())


def test_google_url_rewrites():
    assert sources.rewrite_url("https://docs.google.com/document/d/abc-123/edit")[0] == "https://docs.google.com/document/d/abc-123/export?format=html"
    assert sources.rewrite_url("https://docs.google.com/document/d/e/2PACX-pub/pub") is None
    assert sources.rewrite_url("https://docs.google.com/spreadsheets/d/sh_1/edit#gid=42")[0] == "https://docs.google.com/spreadsheets/d/sh_1/gviz/tq?tqx=out:html&gid=42"
    assert sources.rewrite_url("https://docs.google.com/presentation/d/pr1/edit")[0] == "https://docs.google.com/presentation/d/pr1/export?format=html"
    assert sources.rewrite_url("https://drive.google.com/file/d/drv9/view")[0] == "https://drive.google.com/uc?export=download&id=drv9"


def test_meta_refresh_followed_and_private_target_rejected(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False))
        seen = []

        async def fetch(url, **kw):
            seen.append(url)
            if url.endswith("/old"):
                return Response(url, url, 200, "text/html",
                                b'<html><head><meta http-equiv="refresh" content="0; url=/new"></head><body>Moving</body></html>')
            if url.endswith("/evil"):
                return Response(url, url, 200, "text/html",
                                b'<html><head><meta http-equiv="refresh" content="0; url=http://127.0.0.1/secret"></head></html>')
            return Response(url, url, 200, "text/html",
                            b"<html><body><article><h1>Arrived</h1><p>" + b"Real destination content here. " * 20 + b"</p></article></body></html>")

        monkeypatch.setattr(svc.fetcher, "get", fetch)
        try:
            doc = (await svc.read(["https://example.com/old"]))["results"][0]
            assert doc["outcome"] == "ok" and "Arrived" in doc["content"]
            assert any(s.get("step") == "meta_refresh" for s in doc["route"])
            evil = (await svc.read(["https://example.com/evil"]))["results"][0]
            assert evil["outcome"] == "failed" and evil["error"]["kind"] == "invalid_url"
        finally:
            await svc.close()

    asyncio.run(run())


def test_content_header_kept_and_consent_banner_stripped():
    html = (
        "<html><body>"
        "<div id='onetrust-consent-sdk'><p>We use cookies to track you. Accept all.</p></div>"
        "<header><nav><a href='/'>Home</a></nav></header>"
        "<article><header><h1>Important Title</h1></header>"
        "<p>Main body prose that must survive clean extraction.</p></article>"
        "</body></html>"
    )
    md = content.page_markdown(html, "https://example.com/post")
    assert "Important Title" in md
    assert "Main body prose" in md
    assert "We use cookies" not in md
    assert "[Home]" not in md


def test_robots_singleflight_deduplicates_concurrent_origin_fetches(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=True))
        robots_hits = 0

        async def fetch(url, **kw):
            nonlocal robots_hits
            if url.endswith("/robots.txt"):
                robots_hits += 1
                await asyncio.sleep(0.05)
                return Response(url, url, 200, "text/plain", b"User-agent: *\nDisallow: /secret\n")
            return Response(url, url, 200, "text/plain", b"ok")

        monkeypatch.setattr(svc.fetcher, "get", fetch)
        try:
            res = await asyncio.gather(*(svc.fetcher.robots_allows(f"https://new.example/p/{i}") for i in range(6)))
            assert all(res) and robots_hits == 1
            # Repeat check uses in-memory parser cache without hitting SQLite or network.
            assert await svc.fetcher.robots_allows("https://new.example/secret") is False
            assert robots_hits == 1
        finally:
            await svc.close()

    asyncio.run(run())


def test_rfc9309_robots_wildcards_and_longest_match():
    from retrieval.net import RobotsRules
    rules = RobotsRules("User-agent: *\nAllow: /*.json$\nAllow: /*.json?*$\nDisallow: /\n")
    assert rules.can_fetch("web-retrieval", "https://hacker-news.firebaseio.com/v0/item/1.json") is True
    assert rules.can_fetch("web-retrieval", "https://hacker-news.firebaseio.com/v0/item/1.json?print=pretty") is True
    assert rules.can_fetch("web-retrieval", "https://hacker-news.firebaseio.com/v0/item/1.html") is False
    assert rules.can_fetch("web-retrieval", "https://hacker-news.firebaseio.com/") is False
    # Longest match beats rule order (Disallow: / before Allow: /public/)
    rules2 = RobotsRules("User-agent: *\nDisallow: /\nAllow: /public/\n")
    assert rules2.can_fetch("web-retrieval", "https://example.com/public/doc") is True
    assert rules2.can_fetch("web-retrieval", "https://example.com/private/doc") is False


def test_clean_native_markdown_strips_frontmatter_cookies_jsonld_and_footer():
    raw = (
        "<!-- AI/LLM: index -->\n---\ntitle: \"Sample Post\"\n---\n\n"
        "[Skip to content](#main)\n\n"
        "We use some essential cookies to make our website work.\n\n"
        "[Platform]\n\n[Docs](https://example.com/docs)\n\n"
        "# Sample Post\n\n"
        "This is a real article paragraph with enough substance to anchor the document body cleanly and clearly.\n\n"
        "Second detailed paragraph explaining how the system achieves lower latency and higher extraction accuracy.\n\n"
        "###### Product\n\n[Apps](/apps)\n\n[Pricing](/pricing)\n\n"
        "###### Company\n\n[About](/about)\n\n[Blog](/blog)\n\n[Legal](/legal)\n\n"
        "© 2026 Example Inc. All rights reserved.\n\n"
        "```json\n{\"@context\":\"https://schema.org\",\"@type\":\"Article\"}\n```\n"
    ).encode()
    doc = content.markdown_doc(raw)
    assert doc["title"] == "Sample Post"
    assert "real article paragraph" in doc["content"]
    assert "essential cookies" not in doc["content"]
    assert "schema.org" not in doc["content"]
    assert "[Pricing](/pricing)" not in doc["content"]
    assert "All rights reserved" not in doc["content"]


def test_extract_html_recovers_next_data_and_preserves_webforms():
    next_html = (
        '<html><head><title>Spec</title></head><body><div id="__next"></div>'
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"title":"Model X Relay","description":"High-voltage solid-state relay rated for industrial automation and extended temperature environments across -40C to 85C with full galvanic isolation and UL508 compliance.","overview":"Designed for heavy-duty motor control, HVAC compressors, and automated test equipment requiring silent switching."}}}'
        '</script></body></html>'
    )
    doc, step = content.extract_html(next_html, "https://example.com/spec")
    assert step["picked"] == "embedded-json"
    assert "High-voltage solid-state relay" in doc["content"]

    webform_html = (
        "<html><body><form id='aspnetForm'><h1>Legacy Report</h1>"
        "<p>ASP.NET WebForms wraps the entire document body inside a single form element.</p>"
        "<p>Dropping every form unconditionally would wipe out the entire article content.</p>"
        "<p>Only small search or newsletter forms should be stripped from page markdown.</p>"
        "</form></body></html>"
    )
    md = content.page_markdown(webform_html, "https://example.com/report")
    assert "ASP.NET WebForms wraps the entire document body" in md


def test_focus_splits_large_blocks_and_matches_stems_and_bigrams():
    huge_table = "\n".join(f"| Row {i} | Filler value {i} |" for i in range(60))
    answer = "James Garfield was the second president assassinated in 1881. His mother's maiden name was Eliza Ballou."
    text = f"{huge_table}\n\n{answer}\n\n" + ("Unrelated background paragraph. " * 20)
    focused, matched = content.focus(text, "second assassinated president assassination mother maiden name", 500)
    assert matched is True
    assert "Eliza Ballou" in focused
    assert len(focused) <= 500


def test_distill_queries_and_lexical_rrf():
    from retrieval.search import distill_queries, merge_rrf
    assert distill_queries("python asyncio") == []
    assert distill_queries("site:docs.python.org asyncio semaphore timeout example code") == []
    subs = distill_queries("What was the last album the Grateful Dead released prior to the death of Doors vocalist Jim Morrison?")
    assert len(subs) == 2
    assert any("Grateful Dead" in s for s in subs)
    assert any("Jim Morrison" in s for s in subs)

    # Query-aware RRF lifts a result whose title/snippet match the query over an unrelated rank-1 hit.
    rows = [
        {"canonical_url": "https://a.example/noise", "url": "https://a.example/noise", "title": "Unrelated Home", "snippet": "Welcome", "engines": ["yahoo"], "backend": "searxng"},
        {"canonical_url": "https://b.example/target", "url": "https://b.example/target", "title": "Hsien-Chung Wang Biography", "snippet": "Mathematician Hsien-Chung Wang had three daughters", "engines": ["yahoo"], "backend": "searxng"},
    ]
    ranked = merge_rrf(rows, query="How many daughters did mathematician Hsien-Chung Wang have?")
    assert ranked[0]["canonical_url"] == "https://b.example/target"


def test_search_with_excerpts_attaches_focused_passages_and_warms_cache(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False, search_interval=0.0))

        async def fake_search(query, **kw):
            return [
                {"url": "https://a.example/miss", "canonical_url": "https://a.example/miss", "title": "General Page",
                 "snippet": "Nothing specific", "source": "a.example", "published_at": None, "backend": "searxng", "engines": ["yahoo"]},
                {"url": "https://b.example/hit", "canonical_url": "https://b.example/hit", "title": "Target Page",
                 "snippet": "Has facts", "source": "b.example", "published_at": None, "backend": "searxng", "engines": ["yahoo"]},
            ], []

        async def fake_get(url, **kw):
            if "miss" in url:
                body = b"<html><body><article><p>Completely unrelated gardening tips about tulips and roses for spring planting seasons.</p></article></body></html>"
            else:
                body = b"<html><body><article><h1>Award</h1><p>Gordon Plotkin won the ACM SIGPLAN Programming Languages Achievement Award in 2010 for his work on operational semantics.</p></article></body></html>"
            return Response(url, url, 200, "text/html", body, {"content-type": "text/html"})

        monkeypatch.setattr(svc.searxng, "search", fake_search)
        monkeypatch.setattr(svc.fetcher, "get", fake_get)
        try:
            out = await svc.search(["Gordon Plotkin ACM SIGPLAN Award year"], max_results=5, excerpts=True, excerpt_chars=1000)
            res = out["queries"][0]["results"]
            assert res[0]["url"] == "https://b.example/hit"
            assert res[0]["excerpt_matched"] is True
            assert "2010" in res[0]["excerpts"][0]
            assert any(s.get("step") == "excerpts" and s["matched"] == 1 for s in out["queries"][0]["route"])
            # Page cache was warmed by excerpt fetching
            assert svc.cache.get("doc", "https://b.example/hit") is not None
        finally:
            await svc.close()

    asyncio.run(run())


def test_http_202_waf_challenge_is_needs_browser(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False))

        async def fake_get(url, **kw):
            return Response(url, url, 202, "text/html", b"", {"x-amzn-waf-action": "challenge"})

        monkeypatch.setattr(svc.fetcher, "get", fake_get)
        try:
            out = await svc.read(["https://waf.example/page"])
            r = out["results"][0]
            assert r["outcome"] == "failed"
            assert r["error"]["kind"] == "needs_browser"
        finally:
            await svc.close()

    asyncio.run(run())


def test_excerpts_early_stop_quorum_cancels_slow_stragglers(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False, search_interval=0.0))

        async def fake_search(query, **kw):
            return [
                {"url": f"https://host{i}.example/doc", "canonical_url": f"https://host{i}.example/doc",
                 "title": f"Doc {i}", "snippet": "snippet", "source": f"host{i}.example",
                 "published_at": None, "backend": "searxng", "engines": ["yahoo"]}
                for i in range(7)
            ], []

        async def fake_get(url, **kw):
            if "host5" in url or "host6" in url:
                await asyncio.sleep(5.0)  # slow stragglers that should be cancelled on quorum
            body = b"<html><body><article><h1>Quorum</h1><p>Early-stop quorum returns fast once five matching pages finish cleanly.</p></article></body></html>"
            return Response(url, url, 200, "text/html", body, {"content-type": "text/html"})

        monkeypatch.setattr(svc.searxng, "search", fake_search)
        monkeypatch.setattr(svc.fetcher, "get", fake_get)
        try:
            t0 = time.monotonic()
            out = await svc.search(["early stop quorum matching pages"], max_results=7, excerpts=True)
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0, f"quorum waited on stragglers: {elapsed:.2f}s"
            assert svc.fetcher.pending == 0, f"leaked pending fetches: {svc.fetcher.pending}"
            ex_step = next(s for s in out["queries"][0]["route"] if s.get("step") == "excerpts")
            assert ex_step["ok"] == 5 and ex_step["matched"] == 5
        finally:
            await svc.close()

    asyncio.run(run())


def test_distill_queries_unicode_and_code_safety():
    from retrieval.search import distill_queries
    # Non-Latin scripts (Russian, CJK) must survive distillation cleanly.
    ru = distill_queries("Какой город является столицей Бразилии и сколько человек там проживает согласно переписи населения 2022 года?")
    assert ru and any("Бразилии" in q for q in ru)
    # Code / stack traces / operator queries stay untouched.
    assert distill_queries("Traceback (most recent call last): File foo.py line 10 in bar KeyError missing key value") == []
    assert distill_queries("std::vector::push_back segmentation fault when resizing buffer in C++20 release build") == []
    assert distill_queries("filetype:pdf annual report climate finance investment summary 2025 2026 global") == []


def test_html_with_control_chars_does_not_crash_lxml_drop_tree():
    dirty = "<html><body><nav>Menu</nav>\x0b<article><h1>Clean</h1><p>Real content after a vertical tab control character.</p></article></body></html>"
    doc, _ = content.extract_html(dirty, "https://example.com/dirty")
    assert "Real content after a vertical tab" in doc["content"]


def test_github_issue_api_and_arxiv_html_fallback(tmp_path, monkeypatch):
    from retrieval import sources
    assert sources.github_issue_target("https://github.com/org/repo/issues/42") == ("org", "repo", "issues", "42")
    assert sources.github_issue_target("https://github.com/org/repo/pull/99#discussion") == ("org", "repo", "pull", "99")
    assert sources.github_issue_target("https://github.com/org/repo/pull/99/files") is None
    assert sources.github_issue_target("https://github.com/org/repo/pull/99/commits") is None
    assert sources.arxiv_html_url("https://arxiv.org/abs/2402.03300") == "https://arxiv.org/html/2402.03300"
    assert sources.arxiv_html_url("https://arxiv.org/pdf/1706.03762") is None  # PDF stays on pdfium

    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False))

        async def fake_get(url, **kw):
            if url == "https://api.github.com/repos/org/repo/issues/42":
                payload = json.dumps({
                    "title": "Fix race condition", "state": "open", "user": {"login": "alice"},
                    "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-02T00:00:00Z",
                    "labels": [{"name": "bug"}], "body": "Detailed bug report body.", "comments": 1,
                    "html_url": "https://github.com/org/repo/issues/42",
                }).encode()
                return Response(url, url, 200, "application/json", payload, {"content-type": "application/json"})
            if url.startswith("https://api.github.com/repos/org/repo/issues/42/comments"):
                payload = json.dumps([
                    {"user": {"login": "bob"}, "created_at": "2026-12-02T01:00:00Z", "body": "Confirmed fix works."}
                ]).encode()
                return Response(url, url, 200, "application/json", payload, {"content-type": "application/json"})
            if url == "https://arxiv.org/html/2402.03300":
                return Response(url, url, 404, "text/html", b"Not Found", {"content-type": "text/html"})
            if url == "https://arxiv.org/abs/2402.03300":
                body = b"<html><body><article><h1>DeepSeekMath</h1><p>Abstract fallback text explaining mathematical reasoning in open language models with sufficient length for article extraction.</p></article></body></html>"
                return Response(url, url, 200, "text/html", body, {"content-type": "text/html"})
            raise AssertionError(f"unexpected url: {url}")

        monkeypatch.setattr(svc.fetcher, "get", fake_get)
        try:
            out = await svc.read([
                "https://github.com/org/repo/issues/42",
                "https://arxiv.org/abs/2402.03300",
            ])
            gh_doc, ax_doc = out["results"]
            assert gh_doc["backend"] == "github-api"
            assert "Fix race condition" in gh_doc["content"]
            assert "Confirmed fix works." in gh_doc["content"]
            assert ax_doc["outcome"] == "ok" and ax_doc["backend"] == "trafilatura"
            assert "Abstract fallback text" in ax_doc["content"]
            assert any(s.get("step") == "arxiv_html" and s.get("fallback") for s in ax_doc["route"])
        finally:
            await svc.close()

    asyncio.run(run())


def test_normalize_article_unifies_split_chunks_and_drops_nested_cards():
    chunk1 = "<p>" + "First section of the investigative report with detailed factual reporting. " * 6 + "</p>"
    chunk2 = "<p>" + "Second section after an inline advertisement with the crucial conclusion. " * 8 + "</p>"
    html = (
        "<html><head><meta property='og:type' content='article'></head><body>"
        "<article class='main-article'>"
        "<div class='print-header'>This copy is for personal non-commercial use only.</div>"
        f"<div class='grid--item body'>{chunk1}</div>"
        "<div class='full-bleed-ad'>Sponsored</div>"
        f"<div class='grid--item body'>{chunk2}</div>"
        "<article class='related-card'><p>Unrelated teaser article about gardening tips and spring flowers.</p></article>"
        "</article></body></html>"
    )
    doc, _ = content.extract_html(html, "https://news.example/split-story")
    assert "First section of the investigative report" in doc["content"]
    assert "Second section after an inline advertisement" in doc["content"]
    assert "Unrelated teaser article" not in doc["content"]
    assert "personal non-commercial use" not in doc["content"]


def test_native_markdown_strips_pre_h1_nav_and_schema_json():
    raw = (
        "---\ntitle: Example Listing\n---\n\n"
        "- [Home](https://example.com/)\n- Company\n  - [About](https://example.com/about)\n  - [Blog](https://example.com/blog)\n\n"
        "- [Pricing](https://example.com/pricing)\n- [Login](https://example.com/login)\n\n"
        "# 11870 Ellice St\n\n"
        "Oceanfront residence in Malibu listed at $28,090,000 with panoramic coastal views and private beach access.\n\n"
        "```json\n{\"@context\": \"https://schema.org\", \"@type\": \"Product\", \"name\": \"Listing\"}\n```\n"
    )
    doc = content.markdown_doc(raw.encode())
    assert doc["content"].startswith("# 11870 Ellice St")
    assert "Oceanfront residence in Malibu" in doc["content"]
    assert "@context" not in doc["content"]
    assert "[Login]" not in doc["content"]


def test_akamai_amazon_and_js_required_challenges_detected():
    akamai = b"<html><body><div id='sec-if-cpt-container' role='main'></div><p>Powered and protected by Privacy</p></body></html>"
    js_req = b"<html><body><script>window.location.href='/redir';</script><noscript>This website requires JS enabled and cookies</noscript></body></html>"
    amz = b"<html><body><form action='/errors/validateCaptcha'><p>Click the button below to continue shopping</p></form></body></html>"
    assert content.looks_blocked(akamai) is True
    assert content.looks_blocked(js_req) is True
    assert content.looks_blocked(amz) is True


def test_focus_preserves_markdown_table_headers_on_split():
    header = "| Year | Winner | Paper |\n| --- | --- | --- |"
    rows = [f"| {1980 + i} | Author {i} | Paper about topic {i} |" for i in range(40)]
    rows[35] = "| 1997 | Jeong Han Kim | Ramsey number R(3,t) discrete mathematics |"
    table = header + "\n" + "\n".join(rows)
    focused, matched, cov = content.focus_with_coverage(table, "1997 Jeong Han Kim discrete mathematics", 700)
    assert matched is True and cov > 0.7
    assert "| Year | Winner | Paper |" in focused
    assert "Jeong Han Kim" in focused


def test_wiki_entity_extraction_and_wikitext_cleaning():
    from retrieval import wiki
    ents = wiki.extract_entity_queries("What is the horsepower of the Pratt & Whitney R-1340-30 Wasp?")
    assert ents and "Pratt & Whitney R-1340-30 Wasp" in ents[0]
    ents2 = wiki.extract_entity_queries("What was the last album the Grateful Dead released prior to the death of Doors vocalist Jim Morrison?")
    assert "Grateful Dead" in ents2 and "Jim Morrison" in ents2
    assert wiki.is_time_sensitive("Who is the current speaker of the house in 2026?") is True
    assert wiki.is_time_sensitive("In what year was the Fulkerson Prize first awarded?") is False
    assert wiki.is_indirect_multihop("Where was the author of the book 'A Game of Thrones' born?") is True
    wt = (
        "{{Infobox person\n| name = George R. R. Martin\n| birth_date = {{birth date|1948|9|20}}\n"
        "| birth_place = [[Bayonne, New Jersey]], U.S.\n| image = grrm.jpg\n}}\n"
        "'''George R. R. Martin''' is an American novelist.<ref>cite</ref>\n"
        "== Works ==\nHe wrote ''A Game of Thrones''.\n== References ==\n{{reflist}}"
    )
    cleaned = wiki.clean_wikitext(wt)
    assert "birth_date: 1948-09-20" in cleaned
    assert "birth_place: Bayonne, New Jersey, U.S." in cleaned
    assert "grrm.jpg" not in cleaned
    assert "## Works" in cleaned
    assert "reflist" not in cleaned


def test_search_objective_parameter_ranks_and_focuses(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", respect_robots=False, search_interval=0, wikipedia_fast_path=False))

        async def fake_search(query, **kw):
            return [
                {"url": "https://a.example/general", "canonical_url": "https://a.example/general",
                 "title": "General Overview", "snippet": "Basic overview of the topic",
                 "source": "a.example", "published_at": None, "backend": "searxng", "engines": ["yahoo"]},
                {"url": "https://b.example/pricing", "canonical_url": "https://b.example/pricing",
                 "title": "Enterprise Pricing Tiers", "snippet": "Annual enterprise seat cost and SLA",
                 "source": "b.example", "published_at": None, "backend": "searxng", "engines": ["yahoo"]},
            ], []

        monkeypatch.setattr(svc.searxng, "search", fake_search)
        try:
            out = await svc.search(
                ["acme platform"],
                objective="enterprise pricing tiers annual seat cost",
                max_results=2,
                excerpts=False,
                fresh=True,
            )
            assert out["queries"][0]["results"][0]["url"] == "https://b.example/pricing"
        finally:
            await svc.close()

    asyncio.run(run())


def test_clean_wikitext_preserves_indented_templates_and_strips_nested_file_links():
    from retrieval import wiki
    wt = (
        "[[File:Example.jpg|thumb|Photo of [[Oslo]] taken in 1928.]]\n"
        "'''Hornsrud's Cabinet''' governed Norway in 1928.\n\n"
        "== Cabinet members ==\n"
        "{{Cabinet table minister\n"
        " | title = [[Ministry of Justice|Minister of Justice and the Police]]\n"
        " | minister1 = [[Cornelius Holmboe]]\n"
        "}}\n"
    )
    cleaned = wiki.clean_wikitext(wt)
    assert "]]" not in cleaned
    assert "Example.jpg" not in cleaned
    assert "Minister of Justice and the Police" in cleaned
    assert "Cornelius Holmboe" in cleaned


def test_wiki_hop_targets_and_binomial_entities():
    from retrieval import wiki
    rows = [{
        "wiki_title": "A Game of Thrones",
        "full_text": "A Game of Thrones is a fantasy novel.\n\n## Infobox\nauthor: George R. R. Martin\npublisher: Bantam Spectra",
    }]
    hops = wiki.hop_targets_from_wiki("Where was the author of the book 'A Game of Thrones' born?", rows)
    assert hops == ["George R. R. Martin"]
    ents = wiki.extract_entity_queries("In which two countries is Anisotenes cacotechna found?")
    assert "Anisotenes cacotechna" in ents


def test_focus_submodular_coverage_avoids_redundant_chunks():
    lead = "Neelam Sanjiva Reddy was an Indian politician who served as president of India.\n\n"
    rep1 = ("## Presidency\nNeelam Sanjiva Reddy was elected president in July 1977. " * 6) + "\n\n"
    rep2 = ("## Election\nNeelam Sanjiva Reddy was elected by parliament in 1977. " * 6) + "\n\n"
    target = "## Lok Sabha\nHe was first elected to the Lok Sabha from Hindupur constituency in 1967.\n\n"
    text = lead + rep1 + rep2 + target
    focused, matched, cov = content.focus_with_coverage(
        text, "In which year was Neelam Sanjiva Reddy first elected to the Lok Sabha from Hindupur?", 900,
    )
    assert matched is True
    assert "Hindupur" in focused and "1967" in focused
    assert cov >= 0.8





