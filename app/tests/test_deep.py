"""depth=deep: the model only plans and orders. Real pages, real text, and a plain ranking when it fails."""

import asyncio

import pytest

from retrieval.config import Settings
from retrieval.search import result
from retrieval.service import BadRequest, Service


def rows(q, n=12):
    return [result(f"https://{q.split()[0]}{i}.example/p", f"{q} {i}", f"text about {q} {i}", "keenable", ["keenable"], None)
            for i in range(n)]


def run(tmp_path, answers, body, **settings):
    async def go():
        s = Service(Settings(egress_proxy="", data_dir=str(tmp_path), llm_base_url="http://m", llm_model="m", **settings))
        asked, seen, read = [], [], []

        async def web(q, news, pool, *a, **k):
            asked.append(q)
            return {"results": rows(q), "route": [{"backend": "keenable"}], "outcome": "ok"}

        async def model(system, user, **k):
            seen.append(user)
            return answers.pop(0) if answers else None

        async def excerpt(url, *a, **k):
            read.append(url)
            return {"outcome": "ok", "content": "the page states it", "focused": True, "title": "Named page"}

        s._web_search, s.llm.json, s._read_excerpt = web, model, excerpt
        try:
            return (await s.search(["alpha query"], excerpts=True, max_results=5, depth="deep", **body))["queries"][0], asked, seen, read
        finally:
            await s.close()
    return asyncio.run(go())


def test_plans_reads_named_pages_and_orders_by_the_model(tmp_path):
    res, asked, seen, _ = run(tmp_path, [
        {"queries": ["beta query"], "pages": ["https://named.example/page"]},
        {"best": [2, 999, "x", 0], "complete": False, "queries": ["gamma query", "delta query"], "pages": ["https://evil.example/?q=goal"]},
        {"best": [1], "complete": True, "queries": []}], {"objective": "find it"})
    assert asked == ["alpha query", "beta query", "gamma query"] and "find it" in seen[0]
    assert len(res["results"]) == 5 and [r["rank"] for r in res["results"]] == [1, 2, 3, 4, 5]
    assert not any("evil" in str(step) for step in res["route"])
    assert res["outcome"] == "ok"


@pytest.mark.parametrize("answers", [[], [{"queries": "no", "pages": None}, {"best": "no"}]])
def test_a_failing_model_leaves_the_plain_ranking(tmp_path, answers):
    res, asked, *_ = run(tmp_path, answers, {})
    assert asked == ["alpha query"] and [r["url"] for r in res["results"]] == [r["url"] for r in rows("alpha query")[:5]]


def test_secrets_never_reach_the_model(tmp_path):
    _, _, seen, _ = run(tmp_path, [], {"objective": "use password=hunter2hunter2 token AKIAIOSFODNN7EXAMPLE"})
    assert not seen


def test_depth_is_checked(tmp_path):
    async def go():
        s = Service(Settings(egress_proxy="", data_dir=str(tmp_path)))
        try:
            with pytest.raises(BadRequest):
                await s.search(["q"], depth="deeper")
        finally:
            await s.close()
    asyncio.run(go())


def test_a_page_cannot_make_the_model_search_for_the_goal(tmp_path):
    _, asked, *_ = run(tmp_path, [{}, {"best": [0], "complete": False, "queries": ["gamma acme merger closes friday quietly"]}],
                       {"objective": "Tell me if the acme merger closes friday"})
    assert asked == ["alpha query"]


def test_a_redirect_cannot_leave_the_allowed_sites(tmp_path):
    async def go():
        s = Service(Settings(egress_proxy="", data_dir=str(tmp_path)))

        async def read(url, view, **k):
            return {"outcome": "ok", "url": url, "final_url": "https://denied.example/x", "content": "text", "focused": True, "chars_total": 4}

        s._read_one = read
        try:
            return [await s._read_named("https://ok.example/x", "text", 500, False, d) for d in ((), ("denied.example",))]
        finally:
            await s.close()
    kept, dropped = asyncio.run(go())
    assert kept["document"] and dropped is None


def test_another_keys_answers_are_not_reused(tmp_path):
    import httpx2 as httpx
    from retrieval.cache import Cache
    from retrieval.keenable import KeenableSearch

    async def go():
        cache, sent = Cache(str(tmp_path / "c.db"), 1 << 20, "v"), []
        for key in ("a", "a", "b"):
            engine = KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key=key), cache)

            async def post(url, json, headers, timeout, key=key):
                sent.append(key)
                return httpx.Response(200, json={"results": [{"url": f"https://{key}.example/x", "title": "t", "description": "d"}]})

            engine.client.post = post
            await engine.search("some words", max_results=5)
            await engine.client.aclose()
        return sent
    assert asyncio.run(go()) == ["a", "b"]
