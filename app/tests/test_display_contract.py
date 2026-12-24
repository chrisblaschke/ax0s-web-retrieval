"""Public display limits, distinct from the internal evidence retained for ranking."""

import asyncio
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest
from fastmcp import Client

from retrieval import server
from retrieval.config import Settings
from retrieval.response_budget import bounded, cap_passages
from retrieval.service import Service


def make(tmp_path):
    svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="mock",
                           keenable_mode="pro", keenable_hedge_enabled=False, keenable_rescue_enabled=False,
                           wikipedia_fast_path=False))
    svc.keenable.client.post = AsyncMock(return_value=httpx.Response(200, json={"results": [
        {"url": "https://example.org/", "snippet": "The length of a blue whale can exceed 24 meters. " * 80},
        {"url": "https://example.com/", "snippet": "Background information. " * 120 +
         "\n\nBlue whale length records reach 29 metres.\n\nNote: only mature adults were measured."}]}))
    return svc


def test_public_route_counts_provider_cache_and_live_separately(tmp_path):
    async def run():
        svc = make(tmp_path)
        try:
            data = await svc.search(["blue whale length"], excerpts=True, excerpt_chars=500)
            step = data["queries"][0]["route"][-1]
            assert step["ok"] == step["attempted"] == step["provider"] == 2
            assert step["cached"] == step["live"] == step["fetch_starts"] == 0

            urls = [f"https://source{i}.example/" for i in range(3)]
            svc.searxng.search = AsyncMock(return_value=([
                dict(url=url, canonical_url=url, backend="searxng", title="Report") for url in urls], []))
            svc.cache.set("doc", urls[0], {"content": "A blue whale can exceed 24 metres.", "final_url": urls[0]}, 60)

            async def read(url, *a, **kw):
                if url == urls[2]:
                    return {"outcome": "failed"}
                return {"outcome": "ok", "focused": True, "content": "Blue whale length report"}

            svc._read_excerpt = read
            q = (await svc.search(["report"], backend="searxng", excerpts=True))["queries"][0]
            step = q["route"][-1]
            assert step["ok"] == 2 and step["attempted"] == 3 and step["fetch_starts"] == 2
            assert step["provider"] == 0 and step["cached"] == step["live"] == 1
            assert {r.get("excerpt_source") for r in q["results"]} == {"cached", "live", None}
        finally:
            await svc.close()

    asyncio.run(run())


def test_total_and_page_caps_protect_a_distant_qualification():
    note = "Correction: the last count applies only\nto adults."
    claim = "Blue whale length in this table is 29 metres."
    original = {"excerpts": ["Introduction. " * 120, claim, "Unrelated details. " * 120 + "\n\n" + note]}
    query = "blue whale length"
    row = original.copy()
    cap_passages(row, 500, query)
    data = {"notice": "warning", "queries": [{"query": query, "results": [original]}]}
    trimmed = bounded(data, 1000)["queries"][0]["results"][0]
    for item, size in [(row, 500), (trimmed, 1000)]:
        text = "\n".join(item["excerpts"])
        assert len(text) <= size and claim in text and note in text
    assert len(original["excerpts"]) == 3


@pytest.mark.parametrize("fuse", [True, False])
def test_explicit_excerpt_cap_http_mcp_and_cached_default(tmp_path, monkeypatch, fuse):
    async def run():
        svc = make(tmp_path)
        monkeypatch.setattr(server, "svc", svc)
        args = {"queries": ["blue whale length", "blue whale length records"], "excerpts": True, "fuse": fuse}
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
                async def ask(**options):
                    return (await client.post("/v1/search", json={**args, **options})).json()["queries"][0]["results"]

                original = await ask()
                assert all(len(r["excerpts"][0]) > 2200 for r in original)
                explicit = await ask(excerpt_chars=2200)
                assert all(len("\n".join(r["excerpts"])) <= 2200 and r["excerpt_truncated"] for r in explicit)
                assert await ask() == original and svc.keenable.client.post.await_count == 2
            async with Client(server.mcp) as client:
                reply = await client.call_tool("web_search", dict(args, excerpt_chars=500))
                rows = reply.structured_content["queries"][0]["results"]
                assert all(0 < len("\n".join(r["excerpts"])) <= 500 for r in rows)
                late = next(r for r in rows if r["source"] == "example.com")
                assert "29 metres" in late["excerpts"][0] and "only mature adults" in late["excerpts"][0]
        finally:
            await svc.close()

    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "Blue whale facts.\n\n" + "\n".join(f"* Item {i} about blue whale length" for i in range(60)),
    "The blue whale[^1] is the largest animal. " + "Its length is about 30 metres. " * 60,
    "| Name | Length |\n|---|---|\n" + "\n".join(f"| Whale {i}† | {i} m blue whale length |" for i in range(60)),
    "Blue whale length is 30 metres. " * 40 + "\n\n" + "\n".join(f"[^{i}]: Reference title {i}" for i in range(60)),
], ids=["bullets", "inline-footnote", "table-daggers", "reference-list"])
def test_ordinary_markers_do_not_erase_the_excerpt(text):
    row = {"excerpts": [text], "excerpt_matched": True}
    cap_passages(row, 800, "blue whale length")
    assert "blue whale" in row["excerpts"][0].lower() and len(row["excerpts"][0]) <= 800


def test_note_after_a_bullet_list_is_still_kept():
    text = "Blue whale length\n" + "\n".join(f"* Whale {i}" for i in range(80)) + "\n\n† Adults only."
    row = {"excerpts": [text]}
    cap_passages(row, 500, "blue whale length")
    assert row["excerpts"][0].endswith("† Adults only.")


def test_total_cap_focuses_on_the_objective_then_the_query_without_site():
    text = "Acme annual report revenue details. " * 60 + "\n\nCEO compensation was 4 million.\n\n" + "Acme report. " * 80
    data = {"notice": "x", "queries": [{"query": "Acme annual report site:acme.example", "results": [{"excerpts": [text]}]}]}
    assert "4 million" in bounded(data, 1000, "CEO compensation")["queries"][0]["results"][0]["excerpts"][0]
    assert "revenue" in bounded(data, 1000)["queries"][0]["results"][0]["excerpts"][0]


def test_total_cap_ignores_site_terms_of_fused_queries(monkeypatch):
    seen = set()
    monkeypatch.setattr("retrieval.response_budget.focus", lambda text, goal, chars: (seen.add(goal), (text[:chars], True))[1])
    q = {"query": "acme pay site:acme.example | acme ceo", "queries": ["acme pay site:acme.example", "acme ceo"],
         "results": [{"excerpts": ["Acme pay. " * 400]}]}
    bounded({"notice": "x", "queries": [q]}, 1000)
    assert seen == {"acme pay acme ceo"}


def test_excerpt_cap_ignores_site_terms_of_fused_queries(tmp_path, monkeypatch):
    seen = set()
    monkeypatch.setattr("retrieval.service.cap_passages", lambda row, chars, goal: seen.add(goal))

    async def run():
        svc = make(tmp_path)
        try:
            await svc.search(["blue whale site:example.org", "whale length"], excerpts=True, excerpt_chars=500, fuse=True)
        finally:
            await svc.close()

    asyncio.run(run())
    assert seen == {"blue whale whale length"}
