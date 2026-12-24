"""Provider/cache isolation and request-level checks with no upstream connections."""

import asyncio
import hashlib
import threading
from dataclasses import replace

import httpx2 as httpx
import pytest

from retrieval import config, keenable, service
from retrieval.config import Settings
from retrieval.search import result


def test_search_identity_tracks_provider_policy_and_visible_window():
    def key(settings, n=5, fused=False):
        return service._search_cache_key(
            "When did Cypress Harbour open?", "general", None, None, "auto", True,
            1600, None, (), settings=settings, max_results=n, fused=fused,
        )

    s = Settings(keenable_enabled=True, keenable_api_key="example-tenant-a")
    keys = [
        key(s), key(s, n=6), key(s, fused=True),
        key(replace(s, keenable_enabled=False)),
        key(replace(s, keenable_api_key="")),
        key(replace(s, keenable_api_key="example-tenant-b")),
        key(replace(s, keenable_mode="pro")),
        key(replace(s, keenable_mode="realtime")),
        key(replace(s, keenable_hedge_enabled=False)),
        key(replace(s, keenable_rescue_enabled=False)),
    ]
    assert len(set(keys)) == len(keys)
    assert all("example-tenant" not in k and '"v16"' in k for k in keys)
    assert key(s) == key(replace(s, keenable_mode=" Auto "))
    assert hashlib.sha256(s.keenable_api_key.encode()).hexdigest() not in key(s)


def test_non_provider_cache_shares_count_without_classifying(monkeypatch):
    def unexpected(*args):
        pytest.fail("inactive provider should not classify the query")

    monkeypatch.setattr(service, "initial_mode", unexpected)
    for settings, mode, backend in (
        (Settings(keenable_enabled=False, keenable_api_key="mock"), "general", "auto"),
        (Settings(keenable_enabled=True, egress_proxy=""), "general", "auto"),
        (Settings(keenable_enabled=True, keenable_api_key="mock"), "news", "ddgs"),
        (Settings(keenable_enabled=True, keenable_api_key="mock"), "general", "searxng"),
    ):
        keys = {
            service._search_cache_key("weather", mode, None, None, backend, False, 1600, None, (),
                                      settings=settings, max_results=n)
            for n in (3, 7)
        }
        assert len(keys) == 1


def test_sliced_wikipedia_fast_path_is_not_shared_across_windows():
    settings = Settings(keenable_enabled=False, wikipedia_fast_path=True)
    keys = {
        service._search_cache_key("site:en.wikipedia.org Foo", "general", None, None, "auto",
                                  True, 1600, None, (), settings=settings, max_results=n)
        for n in (3, 7)
    }
    assert len(keys) == 2


def test_cache_and_single_flight_do_not_share_different_visible_windows(tmp_path):
    async def run():
        svc = service.Service(Settings(
            data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True, keenable_api_key="mock", wikipedia_fast_path=False,
        ))
        calls = []

        async def search(query, **kwargs):
            n = kwargs["visible_results"]
            calls.append(n)
            await asyncio.sleep(0)
            return [result(f"https://example.org/{n}", str(n), "hit", "keenable", [], None)], []

        svc.keenable.search = search

        async def ask(n):
            res = await svc.search(["archive"], max_results=n)
            return res["queries"][0]["results"][0]["title"]

        try:
            assert await asyncio.gather(ask(3), ask(6), ask(3)) == ["3", "6", "3"]
            assert await ask(6) == "6" and await ask(3) == "3"
            assert sorted(calls) == [3, 6]
        finally:
            await svc.close()

    asyncio.run(run())


def test_keenable_is_opt_in(monkeypatch):
    assert Settings().keenable_enabled is False
    monkeypatch.delenv("KEENABLE_ENABLED", raising=False)
    monkeypatch.setenv("KEENABLE_API_KEY", "mock")
    assert config.load().keenable_enabled is False
    monkeypatch.setenv("KEENABLE_ENABLED", "true")
    assert config.load().keenable_enabled is True


def test_environment_switches(monkeypatch):
    for name in ("KEENABLE_HEDGE_ENABLED", "KEENABLE_RESCUE_ENABLED", "FUSED_BRANCH_RESERVE"):
        monkeypatch.delenv(name, raising=False)
    defaults = config.load()
    assert defaults.keenable_hedge_enabled and defaults.keenable_rescue_enabled
    assert not defaults.fused_branch_reserve
    monkeypatch.setenv("KEENABLE_HEDGE_ENABLED", "false")
    monkeypatch.setenv("KEENABLE_RESCUE_ENABLED", "false")
    monkeypatch.setenv("FUSED_BRANCH_RESERVE", "true")
    disabled = config.load()
    assert not disabled.keenable_hedge_enabled and not disabled.keenable_rescue_enabled
    assert disabled.fused_branch_reserve


def valid(mode):
    return httpx.Response(200, json={"results": [{"url": "https://archive.example/1", "title": mode}]})


@pytest.mark.parametrize("first", ["realtime", "pro"])
@pytest.mark.parametrize("payload", [
    b"{", b"null", b"{}", b'{"results":null}', b'{"results":{}}', b'{"results":[]}',
    b'{"results":[{"url":123}]}', b'{"results":[{"url":"not a URL"}]}',
])
def test_invalid_200_does_not_cancel_valid_sibling(monkeypatch, first, payload):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0)

    async def run():
        engine = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key="mock", keenable_mode="pro"))
        started = asyncio.Event()
        inspected = asyncio.Event()
        calls = []

        class FirstResponse(httpx.Response):
            def json(self, **kwargs):
                inspected.set()
                return super().json(**kwargs)

        async def post(url, *, json, **kwargs):
            mode = json["mode"]
            calls.append(mode)
            if mode == "realtime":
                started.set()
            await started.wait()
            if mode == first:
                return FirstResponse(200, content=payload)
            # Do not release the good result until the fast response has been parsed.
            await inspected.wait()
            return valid(mode)

        engine.client.post = post
        try:
            rows, errors = await asyncio.wait_for(engine.search("archive", allow_rescue=False), 1)
            assert calls == ["pro", "realtime"] and not errors
            assert [r["title"] for r in rows] == ["pro" if first == "realtime" else "realtime"]
        finally:
            await engine.close()

    asyncio.run(run())


def test_empty_objects_do_not_count_toward_cooldown():
    async def run():
        engine = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key="mock", keenable_mode="pro"))
        responses = iter([
            httpx.Response(200, json={}), httpx.Response(200, json={"results": None}),
            httpx.Response(200, json={"metadata": {}}), httpx.Response(500),
        ])

        async def post(*args, **kwargs):
            return next(responses), []

        engine._post_once = post
        try:
            for _ in range(3):
                assert await engine.search("archive", allow_hedge=False) == ([], [])
                assert engine.consecutive_errors == 0
            assert await engine.search("archive", allow_hedge=False) == ([], ["keenable: HTTP 500"])
            assert engine.consecutive_errors == 1 and engine.available
        finally:
            await engine.close()

    asyncio.run(run())


def test_oversize_extra_fact_cannot_pass_negative_budget(monkeypatch):
    monkeypatch.setattr(keenable, "_extra_fact", lambda *args, **kwargs: "a" * 7000)

    async def run():
        engine = keenable.KeenableSearch(Settings(egress_proxy=""))
        try:
            rows = engine._parse_items(
                [{"url": "https://archive.example/1", "snippet": "archive item " * 10}],
                focus_obj="archive", excerpts=True, excerpt_chars=1600, seen_keys=set(),
            )
            assert len(rows[0]["excerpts"][0]) <= 6500
        finally:
            await engine.close()

    asyncio.run(run())


@pytest.mark.parametrize(("hedge", "allow"), [(True, False), (False, True)])
def test_disabling_global_or_per_call_hedge_prevents_race(monkeypatch, hedge, allow):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0)

    async def run():
        engine = keenable.KeenableSearch(Settings(
            egress_proxy="", keenable_enabled=True, keenable_api_key="mock", keenable_mode="pro", keenable_hedge_enabled=hedge,
        ))
        modes = []

        async def post(url, *, json, **kwargs):
            modes.append(json["mode"])
            await asyncio.sleep(0.01)
            return valid(json["mode"])

        engine.client.post = post
        try:
            rows, errors = await engine.search("archive", allow_hedge=allow)
            assert not errors and rows[0]["title"] == "pro" and modes == ["pro"]
        finally:
            await engine.close()

    asyncio.run(run())


@pytest.mark.parametrize("query", ['"Red Harbour" "Milan" cup final', "total 30000"])
@pytest.mark.parametrize("enabled", [False, True])
def test_rescue_switch_independent_of_hedge(query, enabled):
    async def run():
        engine = keenable.KeenableSearch(Settings(
            egress_proxy="", keenable_enabled=True, keenable_api_key="mock", keenable_mode="pro",
            keenable_hedge_enabled=False, keenable_rescue_enabled=enabled,
        ))
        modes = []

        async def post(url, *, json, **kwargs):
            modes.append(json["mode"])
            return valid(json["mode"])

        engine.client.post = post
        try:
            _, errors = await engine.search(query)
            assert not errors and modes == (["pro", "realtime"] if enabled else ["pro"])
        finally:
            await engine.close()

    asyncio.run(run())


def test_large_objective_read_runs_off_event_loop(tmp_path, monkeypatch):
    async def run():
        svc = service.Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=False))
        event_thread = threading.get_ident()

        def focus(*args, **kwargs):
            assert threading.get_ident() != event_thread
            return "A member", True, 1.0

        monkeypatch.setattr(service.content, "focus_with_coverage", focus)
        svc._cached_doc = lambda *args: {"content": "| member | active |\n" * 20000}
        view = dict(objective="List all members", format="auto", section=None, max_chars=2200, offset=0)
        try:
            doc = await svc._read_one("https://archive.example/1", view, "never", False)
            assert doc["content"] == "A member" and doc["focused"]
        finally:
            await svc.close()

    asyncio.run(run())


@pytest.mark.parametrize("reserved", [False, True])
def test_fused_multi_batch_reads_share_one_quota_per_query(tmp_path, reserved):
    async def run():
        svc = service.Service(Settings(
            data_dir=str(tmp_path), egress_proxy="", keenable_enabled=False,
            wikipedia_fast_path=False, fused_branch_reserve=reserved,
        ))
        starts = []

        async def read(url, *args, **kwargs):
            starts.append(url)
            return {}

        async def search(query, **kwargs):
            rows = [result(f"https://{query}{i}.example/page", "Item", "text", "searxng", [], None) for i in range(7)]
            for batch in (rows[:3], rows[3:]):
                kwargs["on_batch"](batch)
            return rows, []

        async def attach(query, rows, *args, **kwargs):
            await asyncio.gather(*kwargs["prefetched_tasks"].values())
            return rows

        svc._read_one = read
        svc.searxng.search = search
        svc._attach_excerpts = attach
        try:
            await svc.search(["alpha", "beta", "gamma"], fuse=True, excerpts=True, exclude_domains=["alpha0.example"])
            assert len(set(starts)) == len(starts) == service.EXCERPT_MAX_PAGES
            assert "https://alpha0.example/page" not in starts
            counts = [sum(q in url for url in starts) for q in ("alpha", "beta", "gamma")]
            assert counts == ([2, 2, 2] if reserved else [6, 0, 0])
        finally:
            await svc.close()

    asyncio.run(run())


def test_parse_items_never_emits_empty_excerpt_on_oversized_qualified_snippet():
    async def run():
        engine = keenable.KeenableSearch(Settings(egress_proxy="", keenable_api_key="mock"))
        table = "| Member | Status |\n| --- | --- |\n" + "| Country X | Active |\n" * 240
        oversized_note = "\n\nNote: " + ("Qualification detail. " * 320)
        try:
            rows = engine._parse_items(
                [{"url": "https://example.org/members", "title": "Members", "snippet": table + oversized_note}],
                focus_obj="List all members",
                excerpts=True,
                excerpt_chars=2200,
                seen_keys=set(),
            )
            assert len(rows) == 1
            assert rows[0]["excerpts"] and len(rows[0]["excerpts"][0]) > 4000
            assert rows[0]["excerpts"][0].startswith("| Member | Status |")
            assert rows[0]["excerpt_matched"] is False
        finally:
            await engine.close()

    asyncio.run(run())
