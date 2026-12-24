"""Unit tests for Pass 1-6 search & retrieval improvements."""
from __future__ import annotations

import asyncio
import json

import httpx2 as httpx
import pytest

from retrieval import content, keenable, scholar, search, wiki
from retrieval.config import Settings
from retrieval.service import Service


def test_is_query_echo_spam_flags_crossword_and_search_echo():
    q = 'poet "alphabet" "nurse" literary magazine'
    assert search.is_query_echo_spam("https://www.wordplays.com/crossword-solver/poet-alphabet", "Wordplays", q)
    assert search.is_query_echo_spam("https://www.linkedin.com/jobs/poet-alphabet-jobs", "Jobs", q)
    assert search.is_query_echo_spam("https://example.com/search?q=poet+alphabet", "Search", q)
    assert search.is_query_echo_spam(
        "https://example.org/p/%22alphabet%22+poet+nurse+literary+magazine", "Echo", q
    )
    # Legitimate content pages must never be flagged.
    assert not search.is_query_echo_spam("https://en.wikipedia.org/wiki/John_Burnside", "John Burnside", q)
    assert not search.is_query_echo_spam("https://www.linkedin.com/jobs/view/123", "Job", "python engineer jobs linkedin")


def test_is_query_echo_spam_keeps_site_data_portals_and_catches_percent_encoded_echoes():
    # Data portals targeted via site: with %20 or + in query strings must survive.
    usgs_url = (
        "https://planetarynames.wr.usgs.gov/SearchResults?"
        "Approval%20Date%20Beginning=1973&Target=MOON&Feature%20Type=Crater"
    )
    assert not search.is_query_echo_spam(
        usgs_url, "Gazetteer", "site:planetarynames.wr.usgs.gov 1973 Moon feature literary name approved"
    )
    nces_url = "https://nces.ed.gov/collegenavigator/?q=Social+Work&s=CO&id=155681"
    assert not search.is_query_echo_spam(
        nces_url, "College Navigator", 'site:nces.ed.gov/collegenavigator "Social Work" Pittsburg State'
    )
    census_url = "https://data.census.gov/chart/?d=ACS+5-Year+Estimates+Population&t=Florida"
    assert not search.is_query_echo_spam(
        census_url, "Census", 'site:census.gov "Taylor County, Florida" "Population Estimate" "2022"'
    )
    # Non-site percent-encoded echo URLs (both %22 and %20-only) must still be caught.
    echo_url = (
        "https://onlinebooks.library.upenn.edu/webbin/book/browse?"
        "key=%22unwanted%20delivery%22%20literary%20magazine%20bio"
    )
    assert search.is_query_echo_spam(
        echo_url, "Browse", '"unwanted delivery" literary magazine bio'
    )
    pct20_echo_url = (
        "https://onlinebooks.library.upenn.edu/webbin/book/browse?"
        "key=unwanted%20delivery%20literary%20magazine%20bio"
    )
    assert search.is_query_echo_spam(
        pct20_echo_url, "Browse", '"unwanted delivery" literary magazine bio'
    )
    # Normal document filenames containing %20 spaces must never be flagged as query-echo spam.
    assert not search.is_query_echo_spam(
        "https://ir.tesla.com/_flysystem/s3/sec/Tesla%20Q3%202024%20Update%20Letter.pdf",
        "Tesla Q3 2024 Update Letter",
        "Tesla Q3 2024 update letter",
    )
    assert not search.is_query_echo_spam(
        "https://www.sec.gov/Archives/edgar/data/1/Annual%20Report%20Form%2010-K%202023.pdf",
        "Annual Report",
        "Apple annual report form 10-K 2023",
    )
    # Parenthesized site: operators still grant site_ok.
    assert not search.is_query_echo_spam(
        usgs_url, "Gazetteer", "(site:example.org OR site:planetarynames.wr.usgs.gov) 1973 Moon crater"
    )
    # Exclusion -site: must NOT grant site_ok exemption, and scheme-less URLs are not exempt.
    assert search.is_query_echo_spam(
        "https://www.pinterest.com/p/%22unwanted%20delivery%22%20literary%20magazine%20bio",
        "Pin",
        '-site:pinterest.com "unwanted delivery" literary magazine bio',
    )
    assert search.is_query_echo_spam(
        "example.com/search?q=poet+alphabet", "Search", "poet alphabet"
    )


@pytest.mark.parametrize("key", ["s", "q", "search"])
def test_search_parameter_requires_an_echo_or_search_path(key):
    query = "What is the capital of France?"
    assert not search.is_query_echo_spam(f"https://www.n2yo.com/satellite/?{key}=23225", "Catalog", query)
    assert not search.is_query_echo_spam(f"https://example.com/item?{key}=AB-4", "Catalog", query)
    assert search.is_query_echo_spam(f"https://example.com/?{key}=what+is+the+capital+of+france", "", query)
    assert search.is_query_echo_spam(f"https://example.com/?{key}=capital%20france", "", query)
    assert search.is_query_echo_spam(f"https://example.com/search?{key}=23225", "", query)


def test_scholar_preserves_late_title_and_citation():
    title = "A Study of Shifting Ice and Marine Currents in the Arctic Ocean"
    question = 'What did the authors mean by "drift" ' + 'in the discussion of coastal habitats ' * 5
    clean = scholar._clean_query(f'{question} in “{title}” by María López et al. (2019)? site:example.org')
    assert len(clean) <= 180 and clean.startswith(title)
    assert "María López" in clean and "2019" in clean and "example.org" not in clean
    assert scholar._clean_query('Read "Coastal Habitats" by López') == "Read Coastal Habitats by López"


@pytest.mark.parametrize("term", ["drift", "sea ice"])
def test_scholar_keeps_lowercase_context_around_short_quotes(term):
    query = f'how does "{term}" affect coastal habitats in winter? ' + "marine ecology research " * 7
    assert scholar._clean_query(query) == query.replace('"', "")[:180]


def test_domain_excluded_unwraps_proxy_urls():
    from retrieval.service import _domain_excluded

    excl = ("huggingface.co", "kaggle.com")
    assert _domain_excluded("https://datasets-server.huggingface.co/rows?x=1", excl)
    assert _domain_excluded("https://huggingface.co./datasets/foo", excl)
    assert _domain_excluded(
        "https://r.jina.ai/http:/datasets-server.huggingface.co/rows?dataset=LittleSongXX/dsqa", excl
    )
    assert _domain_excluded("https://r.jina.ai/https://huggingface.co./datasets/foo", excl)
    assert _domain_excluded("https://wsrv.nl/?url=https%3A%2F%2Fhuggingface.co%2Fimg.png", excl)
    assert _domain_excluded("https://wsrv.nl/?url=huggingface.co/img.png", excl)
    assert _domain_excluded("https://docs.google.com/viewer?url=https://kaggle.com/datasets/x", excl)
    assert _domain_excluded("https://web.archive.org/web/20261201/https://huggingface.co/datasets/x", excl)
    assert _domain_excluded(
        "https://r.jina.ai/https://web.archive.org/web/20261201/https://huggingface.co/datasets/x", excl
    )
    assert not _domain_excluded("https://en.wikipedia.org/wiki/Hugging_Face", excl)
    assert not _domain_excluded("https://r.jina.ai/https://en.wikipedia.org/wiki/Python", excl)
    # Malformed inner URLs must never raise ValueError.
    for bad in (
        "https://wsrv.nl/?url=http://[bad",
        "https://example.com/?u=https://[::1",
        "https://r.jina.ai/http://[x",
        "https://wsrv.nl/?url=https://ex\u2100ample.com",
    ):
        assert not _domain_excluded(bad, excl)


def test_sanitize_query_for_ddg_web():
    raw = 'site:en.wikipedia.org/wiki/Foo "exact phrase" bar'
    assert search.sanitize_query_for_engine(raw, "duckduckgo web") == "en.wikipedia.org exact phrase bar"
    assert search.sanitize_query_for_engine(raw, "yandex") == raw


def test_quoted_phrase_boost_in_focus_with_coverage():
    text = (
        "Intro paragraph talking about education economics and Stanford University professors. " + ("General overview text. " * 25) + "\n\n"
        "Another long paragraph about economic growth in developing countries and international data. " + ("Statistical table notes. " * 25) + "\n\n"
        "Acknowledgements: Helpful comments were received from Bruce Chapman and Christopher Ryan "
        "on an earlier draft of this academic article."
    )
    focused, matched, cov = content.focus_with_coverage(
        text, '"Bruce Chapman" academic article Stanford', 280
    )
    assert matched
    assert "Bruce Chapman" in focused
    assert cov > 0.3


def test_scholarly_cue_detection_is_general():
    assert scholar.is_scholarly_query("Mihaly et al. 2021 clinical prevalence study")
    assert scholar.is_scholarly_query("doi 10.1038/s41586-020-2649-2")
    assert scholar.is_scholarly_query('academic article "valuable comments" acknowledgements')
    assert not scholar.is_scholarly_query("best pizza in Chicago")
    assert not scholar.is_scholarly_query("weather in Austin tomorrow")


def test_keenable_cleans_markdown_link_noise():
    noisy = "[Edit](https://imdb.com/edit?ref=1)\n![img](https://x.com/a.jpg)\n- [Ray James](https://imdb.com/name/nm0416853/?ref_=ttfc_fcr_2_1)\n\n\n\nWriter credit."
    cleaned = keenable._clean_snippet(noisy)
    assert "imdb.com" not in cleaned
    assert "Ray James" in cleaned
    assert "Writer credit." in cleaned
    assert "\n\n\n" not in cleaned


def test_keenable_keyless_and_burst_429_retry():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((str(req.url), dict(req.headers)))
        if len(calls) == 1:
            return httpx.Response(
                429,
                headers={"X-RateLimit-Remaining": "700", "Retry-After": "0.01"},
                json={"error": "burst"},
            )
        return httpx.Response(
            200,
            headers={"X-RateLimit-Remaining": "699"},
            json={
                "results": [
                    {
                        "url": "https://example.org/paper",
                        "title": "Target Paper",
                        "snippet": "This is a detailed query-focused passage explaining the exact result " * 4,
                        "description": "Generic meta description",
                        "published_at": "2024-05-01T00:00:00Z",
                    }
                ]
            },
        )

    async def run():
        ks = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True))
        await ks.client.aclose()
        ks.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            rows, errs = await ks.search("target paper exact result", excerpts=True, excerpt_chars=800)
            assert not errs
            assert len(calls) == 2
            assert calls[0][0].endswith("/v1/search/public")
            assert len(rows) == 1
            assert rows[0]["backend"] == "keenable"
            assert rows[0]["excerpts"] and "detailed query-focused passage" in rows[0]["excerpts"][0]
            assert ks.available
        finally:
            await ks.close()

    asyncio.run(run())


def test_keenable_hourly_exhaustion_enters_cooldown():
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "120"},
            json={"error": "quota"},
        )

    async def run():
        ks = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True))
        await ks.client.aclose()
        ks.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            rows, errs = await ks.search("test query")
            assert rows == []
            assert errs and "quota exhausted" in errs[0]
            assert not ks.available
        finally:
            await ks.close()

    asyncio.run(run())


def test_fused_multi_query_deduplicates_and_corroborates(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", search_interval=0, wikipedia_fast_path=False))
        try:
            async def fake_uncached(q, news, max_results, time_range, region, lang, backend, **_kw):
                if "alpha" in q:
                    rows = [
                        search.result("https://only-a.example/1", "Only A", "alpha info", "searxng", ["yandex"], None),
                        search.result("https://both.example/win", "Both Win", "alpha beta match", "searxng", ["yandex"], None),
                    ]
                else:
                    rows = [
                        search.result("https://only-b.example/1", "Only B", "beta info", "searxng", ["yandex"], None),
                        search.result("https://both.example/win", "Both Win", "alpha beta match", "searxng", ["yandex"], None),
                    ]
                return {"query": q, "outcome": "ok", "results": rows, "route": [{"backend": "searxng", "ms": 10, "results": 2}]}

            monkeypatch.setattr(svc, "_search_uncached", fake_uncached)
            res = await svc.search(["alpha query", "beta query"], objective="alpha beta match", max_results=5, fuse=True)
            assert len(res["queries"]) == 1
            q0 = res["queries"][0]
            assert q0["outcome"] == "ok"
            urls = [r["canonical_url"] for r in q0["results"]]
            assert len(urls) == len(set(urls)) == 3
            assert urls[0] == "https://both.example/win"
        finally:
            await svc.close()

    asyncio.run(run())


def test_keenable_neural_order_preserved_with_inplace_wiki_upgrade(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", search_interval=0, keenable_enabled=True, keenable_api_key="test-key"))
        try:
            async def fake_keenable(q, **_kw):
                r1 = search.result("https://first.example/exact", "Neural Rank 1", "exact answer here", "keenable", ["keenable"], None)
                r1["excerpts"] = ["Neural Rank 1 excerpt text that answers the question."]
                r1["excerpt_matched"] = True
                r2 = search.result("https://en.wikipedia.org/wiki/Target_Entity", "Target Entity", "short", "keenable", ["keenable"], None)
                r2["excerpts"] = ["Short keenable wiki snippet."]
                r2["excerpt_matched"] = True
                r3 = search.result("https://third.example/info", "Neural Rank 3", "third info", "keenable", ["keenable"], None)
                r3["excerpts"] = ["Third neural excerpt text."]
                r3["excerpt_matched"] = True
                return [r1, r2, r3], []

            async def fake_wiki(_fetcher, _q, _obj, _chars, **_kw):
                w = search.result("https://en.wikipedia.org/wiki/Target_Entity", "Target Entity", "wiki", "wikipedia", ["wikipedia"], None)
                w["excerpts"] = ["Rich MediaWiki infobox + table excerpt!"]
                w["excerpt_matched"] = True
                w["wiki_coverage"] = 0.8
                w["wiki_pred_coverage"] = 0.8
                w["wiki_pred_count"] = 2
                w["wiki_generic"] = False
                w["wiki_disambig"] = False
                w["wiki_title"] = "Target Entity"
                w["wiki_aliases"] = []
                return [w]

            monkeypatch.setattr(svc.keenable, "search", fake_keenable)
            monkeypatch.setattr(wiki, "search_wikipedia", fake_wiki)
            res = await svc.search(["long multi clue query about Target Entity facts"], excerpts=True, max_results=10)
            rows = res["queries"][0]["results"]
            # Neural Rank 1 must stay Rank 1; Rank 2 Wikipedia gets upgraded in-place with MediaWiki excerpt.
            assert [r["canonical_url"] for r in rows[:3]] == [
                "https://first.example/exact",
                "https://en.wikipedia.org/wiki/Target_Entity",
                "https://third.example/info",
            ]
            assert "Rich MediaWiki infobox" in rows[1]["excerpts"][0]
        finally:
            await svc.close()

    asyncio.run(run())


def test_keenable_deduplicates_www_and_strips_wiki_chrome():
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://www.example.org/data/table",
                        "title": "Table WWW",
                        "snippet": "Jump to navigationJump to search Heading[edit] Actual table content " * 8,
                    },
                    {
                        "url": "https://example.org/data/table/",
                        "title": "Table Non-WWW",
                        "snippet": "Duplicate table content " * 6,
                    },
                    {
                        "url": "https://other.org/page",
                        "title": "Other",
                        "snippet": "Unique second page content " * 8,
                    },
                ]
            },
        )

    async def run():
        ks = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True))
        await ks.client.aclose()
        ks.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            rows, errs = await ks.search("table content", excerpts=True)
            assert not errs
            assert len(rows) == 2
            assert "Jump to navigation" not in rows[0]["excerpts"][0]
            assert "[edit]" not in rows[0]["excerpts"][0]
        finally:
            await ks.close()

    asyncio.run(run())


def test_keenable_pro_hedges_to_realtime_on_tail_spike(monkeypatch):
    seen_modes: list[str] = []

    async def fake_post(self, url, payload, headers, *, api_key, timeout):
        mode = payload.get("mode")
        seen_modes.append(mode)
        if mode == "pro":
            await asyncio.sleep(0.5)
            return httpx.Response(200, json={"results": [{"url": "https://slow-pro.example/a", "title": "Pro", "snippet": "slow pro " * 30}]}), []
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"results": [{"url": "https://fast-rt.example/a", "title": "RT", "snippet": "fast realtime " * 30}]}), []

    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0.05)
    monkeypatch.setattr(keenable.KeenableSearch, "_post_once", fake_post)

    async def run():
        ks = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key="k-test", keenable_mode="pro"))
        try:
            rows, errs = await ks.search("slow query tail spike test", excerpts=True)
            assert not errs
            assert seen_modes == ["pro", "realtime"]
            assert rows and rows[0]["url"] == "https://fast-rt.example/a"
        finally:
            await ks.close()

    asyncio.run(run())


def test_direct_file_site_target_avoids_section_prefixes():
    from retrieval.service import _is_direct_file_site_target

    assert not _is_direct_file_site_target("scholar.google.com/citations", existing_count=10)
    assert not _is_direct_file_site_target("gov.uk/aaib-reports", existing_count=10)
    assert not _is_direct_file_site_target("example.org/wiki/", existing_count=0)
    assert _is_direct_file_site_target("supremecourt.gov/orders/121514zor.pdf", existing_count=10)
    assert _is_direct_file_site_target("timeshighereducation.com/json/data.json", existing_count=10)
    assert _is_direct_file_site_target("gov.uk/aaib-reports", existing_count=1)


def test_keenable_hybrid_quoted_semantic_blends_unique_tail_hits(monkeypatch):
    seen: list[tuple[str, str]] = []

    async def fake_post(self, url, payload, headers, *, api_key, timeout):
        q = payload["query"]
        m = payload["mode"]
        seen.append((q, m))
        if '"' in q:
            items = [
                {"url": f"https://quoted.example/{i}", "title": f"Q{i}", "snippet": f"Quoted literal result {i} " * 15}
                for i in range(1, 11)
            ]
            return httpx.Response(200, json={"results": items}), []
        items = [
            {"url": "https://quoted.example/1", "title": "Q1 dup", "snippet": "Duplicate " * 20},
            {"url": "https://semantic.example/gold1", "title": "Semantic 1", "snippet": "True semantic hit 1 " * 15},
            {"url": "https://semantic.example/gold2", "title": "Semantic 2", "snippet": "True semantic hit 2 " * 15},
            {"url": "https://semantic.example/gold3", "title": "Semantic 3", "snippet": "True semantic hit 3 " * 15},
        ]
        return httpx.Response(200, json={"results": items}), []

    monkeypatch.setattr(keenable.KeenableSearch, "_post_once", fake_post)

    async def run():
        ks = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key="k-test", keenable_mode="pro"))
        try:
            rows, errs = await ks.search('Ireland water structure "stability" restaurant hotel', max_results=10, excerpts=True)
            assert not errs
            assert any('"' not in q and m == "realtime" for q, m in seen)
            top10 = [r["url"] for r in rows[:10]]
            # Ranks 1-7 preserve literal quoted results; ranks 8-10 blend 3 unique semantic hits.
            assert top10[:7] == [f"https://quoted.example/{i}" for i in range(1, 8)]
            assert top10[7:10] == [
                "https://semantic.example/gold1",
                "https://semantic.example/gold2",
                "https://semantic.example/gold3",
            ]
            # When the quoted phrase IS matched, no extra semantic rescue call is made.
            seen.clear()
            rows2, errs2 = await ks.search('Ireland water "Quoted literal result" restaurant hotel', max_results=10, excerpts=True)
            assert not errs2
            assert len(seen) == 1
            assert len(rows2) == 10
        finally:
            await ks.close()

    asyncio.run(run())
