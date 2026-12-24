"""Public controls and provider failures; no live requests or credentials."""

import asyncio
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest
from fastmcp import Client

from retrieval import keenable, server, wiki
from retrieval.config import Settings
from retrieval.response_budget import bounded
from retrieval.search import SearXNG, result
from retrieval.service import BadRequest, Service, _excluded_source
from retrieval.service_common import SourcePolicy


def make(tmp_path, keyed=False):
    return Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=keyed,
                            keenable_api_key="mock" if keyed else "", keenable_mode="pro",
                            keenable_hedge_enabled=False, keenable_rescue_enabled=False))


def hit(url, date=None):
    return result("https://" + url, "Report", "News report", "searxng", ["sample"], date)


def candidates():
    return [hit("notexample.org/a"), hit("example.org.evil.net/a"), hit("ads.example.org/x"),
            hit("example.org/undated"), hit("example.org/old", "2025-01-01T00:01:00+03:00"),
            hit("example.org/invalid", "not a date"), hit("example.org/b", "2025-01-02"),
            hit("docs.example.org/a", "2025-01-02T01:00:00+01:00"),
            hit("news.example.org/a", "2025-01-02T23:59:59Z"), hit("example.org/new", "2025-01-03")]


FILTERS = dict(include_domains=["WWW.Example.ORG."], exclude_domains=["ads.example.org"],
               start_date="2025-01-02", end_date="2025-01-02")


@pytest.mark.parametrize("keyed", [True, False])
@pytest.mark.parametrize("fuse", [True, False])
def test_filters_apply_before_limit_and_partition_cache(tmp_path, monkeypatch, keyed, fuse):
    async def run():
        svc = make(tmp_path, keyed)
        sent = []

        async def web(self, query, **kw):
            assert not keyed
            sent.append(query)
            return candidates(), []

        monkeypatch.setattr(SearXNG, "search", web)

        async def post(url, *, json, **kw):
            sent.append(json["query"])
            if len(sent) <= 2:
                assert json["published_after"] == json["published_before"] == "2025-01-02"
            return httpx.Response(200, json={"results": candidates()})

        svc.keenable.client.post = post
        queries = ["report", "report site:docs.example.org/a"]
        try:
            async def ask(**filters):
                return (await svc.search(queries, fuse=fuse, max_results=3, **filters))["queries"]

            rows = await ask(**FILTERS)
            assert len(rows) == (1 if fuse else 2)
            assert {r["source"] for r in rows[0]["results"]} == {"example.org", "docs.example.org", "news.example.org"}
            if not fuse:
                assert [r["source"] for r in rows[1]["results"]] == ["docs.example.org"]
            assert "report site:example.org" in sent and queries[1] in sent
            assert len(sent) == 2
            await ask(**FILTERS)
            assert len(sent) == 2
            await ask(**{**FILTERS, "start_date": None})
            await ask(**{**FILTERS, "include_domains": ["docs.example.org", "news.example.org"]})
            # The provider sees the same request for the site: query; only our own filter changed.
            assert len(sent) == (5 if keyed else 6)
        finally:
            await svc.close()

    asyncio.run(run())


def test_filter_redirects_unknown_dates_and_news(tmp_path, monkeypatch):
    async def run():
        svc = make(tmp_path)

        async def web(query, **kw):
            rows = [hit("example.org/undated"), hit("example.org/late", "2026-01-01"), hit("outside.org")]
            if kw.get("on_batch"):
                kw["on_batch"](rows)
            return rows, []

        async def attach(query, rows, *a, excluded, **kw):
            assert _excluded_source({"route": [{"to": "https://outside.org/"}]}, excluded)
            assert _excluded_source({"url": "https://example.org/?url=https://outside.org/"}, excluded)
            assert [r["url"] for r in rows] == ["https://example.org/undated"]
            return [dict(rows[0], published_at="2025-01-02")]

        svc.searxng.search = web
        svc._attach_excerpts = attach
        svc.ddgs.plan = lambda **kwargs: ["test"]
        svc.ddgs.search = AsyncMock(return_value=candidates())
        monkeypatch.setattr(server, "svc", svc)
        try:
            args = dict(queries=["report"], **FILTERS)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
                reply = await client.post("/v1/search", json=dict(args, excerpts=True))
                assert reply.json()["queries"][0]["results"][0]["published_at"] == "2025-01-02"
            async with Client(server.mcp) as client:
                reply = await client.call_tool("web_search", dict(args, mode="news"))
                rows = reply.structured_content["queries"][0]["results"]
                assert len(rows) == 3 and all(r["published_at"] for r in rows)
            assert (await svc.search(**args))["queries"][0]["outcome"] == "empty"
        finally:
            await svc.close()

    asyncio.run(run())


@pytest.mark.parametrize("args", [dict(start_date="2025-02-29"), dict(end_date="20250101"),
                                  dict(start_date="2025-02-01", end_date="2024-12-01"),
                                  dict(start_date="2025-02-01", time_range="day"),
                                  dict(include_domains=["foo.com OR bar.com"]), dict(include_domains=["*"])])
def test_invalid_filters(tmp_path, args):
    async def run():
        svc = make(tmp_path)
        try:
            with pytest.raises(BadRequest):
                await svc.search(["report"], **args)
        finally:
            await svc.close()
    asyncio.run(run())


@pytest.mark.parametrize("tool, args", [("search", {"queries": ["one", "two"]}), ("read", {"urls": ["https://example.org/"]}),
                                        ("extract", {"url": "https://example.org/", "fields": {"item": "a"}})])
def test_real_http_and_mcp_budget(tmp_path, monkeypatch, tool, args):
    async def run():
        svc = make(tmp_path)
        monkeypatch.setattr(server, "svc", svc)
        content = 'λ🦊\\\n"' * 8000
        svc.searxng.search = AsyncMock(return_value=([dict(hit(f"example.org/{i}"), snippet=content) for i in range(5)], []))
        svc._read_one = AsyncMock(return_value={"url": "https://example.org/", "content": content,
                                                "chars_total": len(content), "outcome": "ok", "route": [], "truncated": False})
        svc._raw = AsyncMock(return_value=("<p>test</p>", "https://example.org/", True))
        svc._run_extract = AsyncMock(return_value={"fields": {"item": ["exact"] * 2000}, "field_errors": {}, "tables": None})
        try:
            params = dict(args, max_total_chars=2400)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
                response = await client.post("/v1/" + tool, json=params)
                assert response.status_code == 200 and len(response.text) <= 2400
            async with Client(server.mcp) as client:
                reply = await client.call_tool("web_" + tool, params)
                assert len(reply.content[0].text) <= 2400
            for data in [response.json(), reply.structured_content]:
                assert data["budget_truncated"]
                if tool == "read":
                    row = data["results"][0]
                    assert row["content"] and row["truncated"] and row["next_offset"] == len(row["content"])
                elif tool == "search":
                    assert all(q["results"][0]["url"] for q in data["queries"])
                else:
                    assert data["fields"]["item"] and set(data["fields"]["item"]) == {"exact"}
        finally:
            await svc.close()

    asyncio.run(run())


def test_budget_respects_metadata_offsets_and_whole_table_rows():
    doc = dict(content="x" * 10000, offset=3000)
    data = {"notice": "untrusted", "results": [doc]}
    limited = bounded(data, 1000)["results"][0]
    assert limited["next_offset"] == 3000 + len(limited["content"])
    assert bounded(data, None) is data and len(doc["content"]) == 10000
    assert bounded(data, 20000) is data
    assert bounded(dict(data, metadata="x" * 1000), 1000)["error"]["kind"] == "budget_too_small"
    row = ["one", "two", "x" * 300]
    out = bounded({"notice": "untrusted", "tables": [{"rows": [row] * 30}]}, 1000)
    assert out["budget_truncated"] and out["tables"][0]["rows"] == [row, row]


def test_non_retryable_domain_error_does_not_disable_provider():
    async def run():
        engine = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True))
        engine.client.post = AsyncMock(side_effect=[
            httpx.Response(429, json={"code": "public_domain_requires_api_key", "retryable": False}),
            httpx.Response(200, json={"results": [hit("example.org/b")]})])
        try:
            rows, errs = await engine.search("first")
            assert not rows and "non-retryable" in errs[0] and engine.available
            rows, errs = await engine.search("second")
            assert rows and not errs and engine.client.post.await_count == 2
        finally:
            await engine.close()

    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 402, 403, 429, "timeout"])
def test_keenable_cooldown_and_fallback(tmp_path, monkeypatch, status):
    async def run():
        svc = make(tmp_path, True)
        attempts = 0

        async def post(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if status == "timeout":
                raise httpx.ReadTimeout("no response")
            return httpx.Response(status, json={"retryable": status == 429, "retry_after_seconds": 120})

        async def web(*args, **kw):
            return [hit("example.org/fallback")], []

        monkeypatch.setattr(SearXNG, "search", web)
        svc.keenable.client.post = post
        try:
            count = 3 if status == "timeout" else 1
            for i in range(count + 1):
                q = (await svc.search([f"report {i}"]))["queries"][0]
                assert q["results"][0]["url"].endswith("/fallback")
                if i == 0:
                    assert q["route"][0]["error"].startswith("keenable:")
                assert q["outcome"] == "ok"  # the free engines answered in full; the route says Keenable didn't
                if i == count:
                    assert "cooldown" in q["route"][0]["skipped"]
            assert attempts == (2 * count if status == "timeout" else count)  # a lost reply is asked for once more
            assert not svc.keenable.available
        finally:
            await svc.close()

    asyncio.run(run())


@pytest.mark.parametrize("fallback", [True, False])
def test_out_of_credits_uses_public_pool_when_allowed(fallback):
    async def run():
        engine = keenable.KeenableSearch(Settings(
            egress_proxy="", keenable_enabled=True, keenable_api_key="k", keenable_public_fallback=fallback))
        sent = []

        async def post(url, json, headers, timeout):
            sent.append((url.rsplit("/v1/", 1)[1], "X-API-KEY" in headers, json["mode"]))
            if "X-API-KEY" in headers:
                return httpx.Response(402, json={"code": "insufficient_credits"})
            return httpx.Response(200, json={"results": [hit("example.org/b")]})

        engine.client.post = post
        try:
            rows, errs = await engine.search("compare long keyword query", mode="pro")
            assert engine.out_of_credits and engine.request_stats()["key_out_of_credits"]
            if not fallback:
                assert not rows and "402" in errs[0] and not engine.available and len(sent) == 1
                return
            assert rows and not errs and engine.available
            await engine.search("second")
            assert sent == [("search", True, "pro"), ("search/public", False, "pro"), ("search/public", False, "pro")]
            engine.no_credits_until = 0
            await engine.search("third", mode="pro")
            assert sent[3][:2] == ("search", True)
        finally:
            await engine.close()

    asyncio.run(run())


@pytest.mark.parametrize("streaming", [True, False])
def test_fallback_keeps_local_evidence(tmp_path, monkeypatch, streaming):
    async def run():
        svc = make(tmp_path, True)
        svc.keenable.client.post = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
        monkeypatch.setattr(wiki, "search_wikipedia", AsyncMock(return_value=[]))
        page = "\n\n".join(f"Barton appeared in production {i}. " * 14 for i in range(12))
        page += "\n\n## Infobox\ndeathDate: 1954-06-07"
        url = "https://example.org/bio"
        svc.cache.set("doc", url, {"content": page, "backend": "page-markdown", "final_url": url}, 60)

        async def web(self, query, **kw):
            rows = [hit("example.org/bio")]
            if kw.get("on_batch"):
                kw["on_batch"](rows)
                await asyncio.sleep(0)
            return rows, []

        monkeypatch.setattr(SearXNG, "search", web)
        try:
            query = "When did Barton die?" + ("" if streaming else " site:example.org")
            data = await svc.search([query], excerpts=True, excerpt_chars=600)
            assert "deathDate: 1954-06-07" in data["queries"][0]["results"][0]["excerpts"][0]
        finally:
            await svc.close()

    asyncio.run(run())


def test_successful_last_credit_keeps_rows_without_rescue(monkeypatch):
    async def run():
        engine = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key="mock"))
        monkeypatch.setattr(keenable, "initial_mode", lambda *a: ("realtime", True))
        monkeypatch.setattr(keenable.routing, "needs_pro_escalation", lambda *a, **kw: True)
        engine.client.post = AsyncMock(return_value=httpx.Response(200, headers={"x-ratelimit-remaining": "0"},
                                                               json={"results": [hit("example.org/a")] }))
        try:
            rows, errs = await engine.search("report")
            assert not errs and rows and not engine.available
            assert engine.client.post.await_count == 1
        finally:
            await engine.close()

    asyncio.run(run())


@pytest.mark.parametrize("url, dropped", [
    ("https://docs.python.org/3/search.html?q=asyncio.Task", False),
    ("https://docs.python.org/issues?q=is%3Aissue+3.13", False),
    ("https://docs.python.org/?url=https://outside.org/", True),
    ("https://r.jina.ai/outside.org/page", True),
    ("https://outside.org/?q=docs.python.org", True),
])
def test_dotted_search_text_stays_inside_the_allowed_set(url, dropped):
    assert _excluded_source({"url": url}, SourcePolicy(allow=("python.org",))) is dropped


@pytest.mark.parametrize("url,allow,dropped", [
    ("https://www.google.com/url?q=https%3A%2F%2Fother.net&src=www.google.com", "google.com", True),
    ("https://www.google.com/url?q=other.net&sa=t", "google.com", True),
    ("https://www.google.com/url?q=https%3A%2F%2Fdocs.google.com&sa=t", "google.com", False),
    ("https://www.google.com/url?q=%2F%2Fother.net%2Fa", "google.com", True),
    ("https://google.com/url?q=https%253A%252F%252Fother.net%2526x%253Dgoogle.com", "google.com", True),
    ("https://wsrv.nl/?url=other.net/images/a.jpg&w=200", "wsrv.nl", True),
    ("https://google.com/search?q=asyncio.Task&hl=en", "google.com", False),
])
def test_redirect_parameters_are_read_one_by_one(url, allow, dropped):
    assert _excluded_source({"url": url}, SourcePolicy(allow=(allow,))) is dropped
    if dropped:
        assert _excluded_source({"url": url}, SourcePolicy(deny=("other.net",)))


@pytest.mark.parametrize("spelling", ["ads.münchen.de", "ads.xn--mnchen-3ya.de"])
def test_exclusion_overrides_inclusion_for_international_hosts(spelling):
    policy = SourcePolicy.parse(["münchen.de"], [spelling], None, None, None)
    for host in ("ads.münchen.de", "ads.xn--mnchen-3ya.de"):
        assert _excluded_source({"url": f"https://{host}/a"}, policy.domains)
        assert _excluded_source({"url": f"https://{host}/a"}, policy.deny)
    assert not _excluded_source({"url": "https://xn--mnchen-3ya.de/a"}, policy.domains)


def test_multiple_domains_use_the_operator_every_site_engine_accepts():
    assert SourcePolicy(allow=("a.org", "b.org")).hint("report") == "report site:a.org | site:b.org"


@pytest.mark.parametrize("data", [{"fields": {"item": ["x" * 4000]}}, {"tables": [{"rows": [["x" * 4000]]}]}])
def test_oversized_extract_is_not_reported_as_unmatched(data):
    out = bounded({"notice": "untrusted", "outcome": "ok", **data}, 1000)
    assert out["outcome"] == "failed" and out["error"]["kind"] == "budget_too_small"
