"""Count actual attempted sends even when a hedge is cancelled or a route fails."""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest

from retrieval import keenable
from retrieval.config import Settings
from retrieval.search import SearXNG
from retrieval.service import Service


def make(tmp_path, **kwargs):
    return Service(Settings(data_dir=str(tmp_path), egress_proxy="", keenable_enabled=True,
                            keenable_api_key="mock-not-for-stats", keenable_mode="pro", **kwargs))


SUCCESS = httpx.Response(200, json={"results": [{"url": "https://example.org/", "snippet": "Report " * 50}]},
                         headers={"X-RateLimit-Remaining": "23", "X-RateLimit-Reset": "2027-01-01T00:00:00Z"})


@pytest.mark.parametrize("recover", [True, False])
def test_headerless_rate_limit(tmp_path, recover):
    async def run():
        svc = make(tmp_path, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        engine = svc.keenable
        engine.client.post = AsyncMock(side_effect=[httpx.Response(429), SUCCESS if recover else httpx.Response(429), SUCCESS])
        try:
            rows, errors = await engine.search("not-for-stats")
            assert bool(rows) == recover and bool(errors) != recover
            assert engine.client.post.await_count == 2 and engine.available == recover
            stats = svc.stats()["keenable_requests"]
            assert "not-for-stats" not in json.dumps(stats)
            assert stats["dispatched"] == 2 and stats["by_purpose"] == {"primary": 1, "retry": 1}
            if recover:
                assert stats["by_status"] == {"200": 1, "429": 1}
                assert stats["quota_remaining"] == 23 and stats["quota_reset_at"].startswith("2027-01-01")
            else:
                assert stats["cooldown_s"] >= 29 and stats["by_status"] == {"429": 2}
                assert await engine.search("retry") == ([], ["keenable: cooling down"])
                assert engine.client.post.await_count == 2
        finally:
            await svc.close()

    asyncio.run(run())


def test_dispatch_includes_inflight_cancelled_and_followup(tmp_path, monkeypatch):
    async def run():
        svc = make(tmp_path, keenable_rescue_enabled=False)
        monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", .01)

        async def post(url, *, json, **kwargs):
            if json["mode"] == "pro":
                await asyncio.Future()
            stats = svc.stats()["keenable_requests"]
            assert stats["dispatched"] == stats["in_flight"] == 2
            return SUCCESS

        svc.keenable.client.post = post
        try:
            await svc.search(["report"])
            svc.keenable.client.post = AsyncMock(side_effect=httpx.ReadTimeout("not-for-stats"))
            await svc.keenable.search("another report", mode="realtime", followup=True, allow_rescue=False)
            stats = svc.stats()
            assert stats["backends"]["keenable"]["calls"] == 1
            req = stats["keenable_requests"]
            assert req["by_purpose"] == {"primary": 1, "hedge": 1, "followup": 1}
            assert req["by_status"] == {"cancelled": 1, "200": 1, "timeout": 1}
            assert req["in_flight"] == 0 and "not-for-stats" not in json.dumps(stats)
        finally:
            await svc.close()

    asyncio.run(run())


def test_count_escalation_and_rescue(tmp_path, monkeypatch):
    async def run():
        svc = make(tmp_path)
        monkeypatch.setattr(keenable, "initial_mode", lambda *a: ("realtime", True))
        monkeypatch.setattr(keenable.routing, "needs_pro_escalation", lambda *a, **kw: True)
        monkeypatch.setattr(keenable, "_rescue", lambda *a, **kw: SimpleNamespace(query="other", mode="pro", head=1, slots=1))
        svc.keenable.client.post = AsyncMock(side_effect=[SUCCESS, SUCCESS, httpx.Response(500)])
        try:
            await svc.keenable.search("report")
            stats = svc.stats()["keenable_requests"]
            assert stats["by_purpose"] == {"primary": 1, "escalation": 1, "rescue": 1}
            assert stats["by_status"] == {"200": 2, "500": 1}
        finally:
            await svc.close()

    asyncio.run(run())


def answer(url, headers, *, remaining=900, reset_in=3600):
    """What Keenable sends back: quota headers without a key, a balance with one."""
    body = json.loads(SUCCESS.content)
    if "X-API-KEY" in headers:
        return httpx.Response(200, json={**body, "usage": {"credits_remaining": 19_000}})
    reset = datetime.now(timezone.utc) + timedelta(seconds=reset_in)
    return httpx.Response(200, json=body, headers={"X-RateLimit-Remaining": str(remaining),
                                                   "X-RateLimit-Reset": reset.isoformat()})


def test_one_upstream_request_serves_every_display_option(tmp_path):
    async def run():
        svc = make(tmp_path, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        sent = []

        async def post(url, *, json, headers, **kwargs):
            sent.append(json["query"])
            return answer(url, headers)

        svc.keenable.client.post = post
        try:
            await svc.search(["report"], max_results=5)
            for options in ({"max_results": 9}, {"objective": "totals"}, {"max_results": 3, "excerpt_chars": 900}):
                assert (await svc.search(["report"], **options))["queries"][0]["results"]
            assert sent == ["report"]
            await svc.search(["report"], max_results=5, fresh=True)
            await svc.search(["report"], max_results=5, time_range="week")
            assert len(sent) == 3
            assert "19,000 credits left" in (await svc.health())["backends"]["keenable"]["note"]
        finally:
            await svc.close()

    asyncio.run(run())


def test_public_first_spends_the_key_on_overflow_and_refusals(tmp_path):
    async def run():
        svc = make(tmp_path, keenable_public_first=True, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        engine, refuse = svc.keenable, None
        sent = []

        async def post(url, *, json, headers, **kwargs):
            pool = "key" if "X-API-KEY" in headers else "public"
            sent.append(pool)
            if pool == refuse:
                return httpx.Response(429, json={"code": "keyless_monthly_budget_exhausted", "retryable": True},
                                      headers={"Retry-After": "500000"})
            return answer(url, headers)

        engine.client.post = post
        try:
            await engine.search("one")
            assert sent == ["public"]
            rows = await asyncio.gather(*(engine.search(f"burst {i}") for i in range(16)))
            assert all(r for r, _ in rows) and sent.count("key") >= 4 and sent.count("public") >= 4
            await asyncio.sleep(.3)
            sent.clear()
            refuse = "public"
            assert (await engine.search("refused"))[0] and (await engine.search("after"))[0]
            assert sent == ["public", "key", "key"] and engine.available
        finally:
            await svc.close()

    asyncio.run(run())


def test_low_public_pool_is_shared_between_calls(tmp_path, monkeypatch):
    async def run():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy="http://proxy.invalid", keenable_enabled=True))
        sent, local, left = [], [], 900

        async def post(url, *, json, headers, **kwargs):
            sent.append(json["query"])
            return answer(url, headers, remaining=left, reset_in=1800)

        async def web(self, query, **kwargs):
            local.append(query)
            return [], ["other: timeout"]

        monkeypatch.setattr(SearXNG, "search", web)
        svc.keenable.client.post = post
        svc.keenable.public.window = 0
        try:
            await svc.search([f"plenty {i}" for i in range(5)])
            assert len(sent) == 5 and not local
            left = 150  # under 400 an hour with half an hour to go
            await svc.search(["last"])
            sent.clear()
            for call in "ab":
                await svc.search([f"{call}{i}" for i in range(5)])
            assert sorted(sent) == ["a0", "a1", "b0", "b1"] and len(local) == 6
        finally:
            await svc.close()

    asyncio.run(run())


def test_a_batch_starts_at_once_within_the_per_second_limit():
    async def run():
        pool = keenable._Pool()
        pool.window = .1
        starts = []

        async def one():
            async with pool.slot():
                starts.append(time.monotonic())

        await asyncio.gather(*(one() for _ in range(20)))
        assert starts[pool.limit - 1] - starts[0] < .05
        assert all(b - a >= .09 for a, b in zip(starts, starts[pool.limit:]))

    asyncio.run(run())


def test_one_search_an_hour_checks_for_new_credits(tmp_path):
    async def run():
        svc = make(tmp_path, keenable_public_first=True)
        engine, keyed, credits = svc.keenable, 0, False

        async def post(url, *, json, headers, **kwargs):
            nonlocal keyed
            await asyncio.sleep(.01)
            if "X-API-KEY" in headers:
                keyed += 1
                if not credits:
                    return httpx.Response(402, json={"code": "insufficient_credits"})
            return SUCCESS

        engine.client.post = post
        engine.credits_remaining = 0
        try:
            rows = await asyncio.gather(*(engine.search(f"batch {i}") for i in range(24)))
            assert all(r for r, _ in rows) and keyed == 1 and engine.out_of_credits
            credits, engine.no_credits_until = True, 0
            engine.public.cool(60)
            assert (await engine.search("topped up"))[0] and not engine.out_of_credits
        finally:
            await svc.close()

    asyncio.run(run())


def test_a_lost_reply_is_asked_for_once_more(tmp_path):
    async def run():
        svc = make(tmp_path, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        svc.keenable.client.post = AsyncMock(side_effect=[httpx.ReadTimeout("silent"), SUCCESS])
        try:
            rows, errors = await svc.keenable.search("report")
            assert rows and not errors
            assert svc.keenable.dispatches == {"primary": 1, "retry": 1}
        finally:
            await svc.close()

    asyncio.run(run())


def test_a_credit_check_without_an_answer_is_repeated_soon():
    engine = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key="k", keenable_public_fallback=True))
    engine.credits_remaining, engine.no_credits_until = 0, 0.0
    assert engine._pick("primary", "pro")[0] is engine.key
    assert engine._pick("primary", "pro")[0] is engine.public
    assert engine.no_credits_until - time.monotonic() <= 60
    asyncio.run(engine.close())


def test_a_slow_reply_is_waited_for_on_the_resend(tmp_path):
    async def run():
        svc = make(tmp_path, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        waits = []

        async def post(url, *, timeout, **kwargs):
            waits.append(timeout)
            if timeout < 4:
                raise httpx.ReadTimeout("slow")
            return SUCCESS

        svc.keenable.client.post = post
        try:
            rows, errors = await svc.keenable.search("report")
            assert rows and not errors and len(waits) == 2 and svc.keenable.available
        finally:
            await svc.close()

    asyncio.run(run())


def test_a_batch_that_nothing_answers_is_not_sent_again(tmp_path):
    """Every search of a batch used to wait for a second silence, and those queued behind them for a third and fourth."""
    async def run():
        svc = make(tmp_path, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        sent = 0

        async def post(url, *, timeout, **kwargs):
            nonlocal sent
            sent += 1
            await asyncio.sleep(timeout / 100)
            raise httpx.ReadTimeout("silent")

        svc.keenable.client.post = post
        try:
            out = await asyncio.gather(*(svc.keenable.search(f"report {i}") for i in range(8)))
            assert not any(rows for rows, _ in out) and not svc.keenable.available
            assert sent == 8
        finally:
            await svc.close()

    asyncio.run(run())


def test_lost_replies_are_all_asked_for_again_while_others_arrive(tmp_path):
    async def run():
        svc = make(tmp_path, keenable_hedge_enabled=False, keenable_rescue_enabled=False)
        seen = set()

        async def post(url, *, json, timeout, **kwargs):
            if json["query"] in ("report 0", "report 1", "report 2", "report 3") and json["query"] not in seen:
                seen.add(json["query"])
                await asyncio.sleep(.05)
                raise httpx.ReadTimeout("lost")
            await asyncio.sleep(.01)
            return SUCCESS

        svc.keenable.client.post = post
        try:
            out = await asyncio.gather(*(svc.keenable.search(f"report {i}") for i in range(8)))
            assert all(rows for rows, _ in out) and svc.keenable.dispatches["retry"] == 4
        finally:
            await svc.close()

    asyncio.run(run())
