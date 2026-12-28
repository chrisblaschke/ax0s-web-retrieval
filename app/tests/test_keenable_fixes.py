import asyncio
import time
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2 as httpx
import pytest

from retrieval import keenable, scholar
from retrieval.config import Settings


def _item(rank, snippet=None, **fields):
    if snippet is None:
        snippet = f"Archive {rank} records event {rank} at venue {rank} in district {rank} of the city."
    return {"url": f"https://archive.example/{rank}", "title": str(rank), "snippet": snippet, **fields}


def _client(api_key="test-key"):
    return keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key=api_key, keenable_mode="pro"))


def _search(query, primary, rescue=(), *, api_key="test-key", busy=False, excerpts=True, **kwargs):
    requests = []

    async def post(url, payload, headers, **options):
        assert payload["disable_cards"]
        requests.append({**{k: v for k, v in payload.items() if k != "disable_cards"}, "timeout": options["timeout"]})
        items = primary if len(requests) == 1 else rescue
        return httpx.Response(200, json={"results": items}), []

    async def run():
        engine = _client(api_key)
        if busy:  # one free start left
            engine.pools[0].starts.extend([time.monotonic()] * (engine.pools[0].limit - 1))
        engine._post_once = post
        try:
            rows, errors = await engine.search(query, max_results=20, excerpts=excerpts, **kwargs)
            assert not errors
            return rows, requests
        finally:
            await engine.close()

    return asyncio.run(run())


@pytest.mark.parametrize("window", [10, 9, None])
def test_rescue_and_stub_demotion_use_visible_window(window):
    items = [_item(i) for i in range(1, 16)]
    items[1]["snippet"] = ""
    rescue = [
        _item(i, f"Report {i} describes a major coastal flood and documents the effect on the port and its residents.")
        for i in range(16, 19)
    ]
    rows, calls = _search('history of the “great flood” at sea', items, rescue, visible_results=window)
    assert calls[0]["max_results"] == 15
    assert [(c["query"], c["mode"]) for c in calls[1:]] == [("history of the great flood at sea", "realtime")]
    take = (window or 10) - 7
    assert [int(r["title"]) for r in rows] == [1, *range(3, 9), *range(16, 16 + take), *range(9, 16), 2]


def test_sparse_primary_stubs_stay_behind_rescue_hits():
    rows, _ = _search(
        "history of the ‘great flood’ at sea", [_item(1, ""), _item(2)], [_item(3, "Flood accounts " * 10)],
    )
    assert [row["title"] for row in rows] == ["2", "3", "1"]


def test_phrase_only_in_hidden_copy_does_not_suppress_rescue():
    items = [_item(i) for i in range(1, 16)]
    items[-1] = _item(15, items[0]["snippet"], title="Great Flood")
    rows, calls = _search('history of the "great flood" at sea', items, [_item(16, "Flood accounts " * 10)])
    assert len(calls) == 2
    assert rows[7]["title"] == "16"
    assert rows[-1]["title"] == "Great Flood"


def test_punctuation_and_spacing_do_not_trigger_unneeded_rescue():
    items = [_item(i) for i in range(1, 16)]
    items[0]["title"] = "The King’s   Landing—harbour"
    _, calls = _search('history of “King\'s Landing harbour” in winter', items)
    assert len(calls) == 1


def test_syndication_demotes_only_the_copy_even_with_strong_tail_clues():
    items = [_item(i) for i in range(1, 16)]
    report = "The theater reopened its doors after years of repairs and the actors returned to the stage on Friday evening."
    items[0] = _item(1, report)
    items[8] = _item(9, "Local news: " + report)
    items[10] = _item(11, "Jack Nicholson accepted an award at the annual ceremony.")
    items[11] = _item(12, "A profile of Jack Nicholson includes a list of film credits and other work.")
    items[12] = _item(13, "The organizers published the complete roster for 1997.")
    rows, calls = _search("Which actors joined Jack Nicholson in 1997?", items, visible_results=10)
    assert len(calls) == 1
    assert [int(r["title"]) for r in rows] == [*range(1, 9), *range(10, 16), 9]


def test_syndicated_copy_inside_head_yields_to_an_independent_source():
    items = [_item(i) for i in range(1, 16)]
    items[3]["snippet"] = items[0]["snippet"].upper()
    rows, _ = _search("archive records", items)
    assert [int(r["title"]) for r in rows] == [1, 2, 3, *range(5, 16), 4]


def test_canonical_duplicates_are_removed_and_copies_and_empty_rows_demoted():
    items = [_item(i) for i in range(1, 10)]
    items[1]["url"] = "http://www.archive.example/1/#section"
    items[2]["snippet"] = items[0]["snippet"]
    items[3]["snippet"] = ""
    items[5]["snippet"] = items[4]["snippet"].upper()
    items[6]["snippet"] = "   "
    rows, _ = _search("archive records", items)
    assert [int(r["title"]) for r in rows] == [1, 5, 8, 9, 3, 6, 4, 7]


@pytest.mark.parametrize("window", [10, 9, 6, 3])
def test_hidden_joint_quote_match_does_not_move_up_or_trigger_rescue(window):
    items = [_item(i) for i in range(1, 16)]
    items[0] = _item(1, "Albion won the cup.", title="Red Harbour")
    items[7] = _item(8, "Red Harbour also hosts rallies.")
    items[14] = _item(15, "The Albion club met at Red Harbour in 1992.")
    rows, calls = _search('"Albion" "Red Harbour" 1992', items, visible_results=window)
    assert len(calls) == 1
    assert [r["url"] for r in rows] == [i["url"] for i in items]


def test_joint_rare_terms_identifier_and_year_preserve_neural_order():
    items = [_item(i) for i in range(1, 16)]
    for i, clue in enumerate(("isotope", "heliostat", "PX7", "1972")):
        items[i]["snippet"] = f"Index entry for {clue}."
    items[10]["snippet"] = "The PX7 model shipped in 1972."
    items[14]["snippet"] = "The 1972 PX7 heliostat used a rare isotope."
    rows, calls = _search("isotope heliostat PX7 1972", items)
    assert len(calls) == 1
    assert [int(r["title"]) for r in rows] == list(range(1, 16))


@pytest.mark.parametrize("host", ["en.wikipedia.org", "commons.wikimedia.org"])
def test_short_wiki_articles_with_shared_boilerplate_remain_in_place(host):
    items = [
        dict(_item(i), url=f"https://{host}/wiki/{i}", snippet=_item(1)["snippet"])
        for i in (1, 2)
    ]
    rows, _ = _search("archive records", [*items, _item(3)])
    assert [r["title"] for r in rows] == ["1", "2", "3"]


@pytest.mark.parametrize(("query", "variant"), [
    ('“Albion” "Milan" "ALBION!"', 'Albion Milan "ALBION!"'),
    ("'Albion' 'Milan' cup final report", '"Albion" Milan cup final report'),
    ('"Albion" "Milan" cup final report', '"Albion" Milan cup final report'),
    ('"Red Harbour" "RED-HARBOUR" cup final report', None),
])
@pytest.mark.parametrize("count", [0, 1, 5])
def test_multi_quote_misses_never_issue_an_unquoted_request(query, variant, count):
    items = [_item(i) for i in range(count)]
    rows, calls = _search(query, items, [_item(16, "Albion played Milan in the cup final. " * 4)])
    expected = [(query, "pro")]
    if variant:
        expected.append((variant, "realtime"))
    assert [(c["query"], c["mode"]) for c in calls] == expected
    assert len(rows) == count + bool(variant)


def test_multi_quote_tail_requires_an_improvement_over_visible_evidence():
    query = '"Red Harbour" "Milan" evening cup final weather attendance'
    items = [_item(i) for i in range(1, 16)]
    items[0]["snippet"] = "Milan."
    items[1]["snippet"] = "Red Harbour."
    items[-1]["snippet"] = "Red Harbour played Milan."
    rescue = [
        _item(16, "Milan at Red Harbour.", url="http://www.archive.example/15/"),
        _item(17, "Milan."),
        _item(18, "Evening cup final weather attendance."),
        _item(19, "Milan won the evening cup final."),
        _item(20, "Milan won.", title="Red-Harbour"),
        _item(21, "Milan and Red Harbour."),
    ]
    rows, calls = _search(query, items, rescue, timeout=0.8)
    assert len(calls) == 2
    assert calls[1] == {
        "mode": "realtime", "max_results": 6, "timeout": 0.8,
        "query": '"Red Harbour" Milan evening cup final weather attendance',
    }
    assert [r["url"] for r in rows] == [i["url"] for i in [*items[:7], rescue[3], rescue[4], *items[7:]]]


def test_high_coverage_without_a_joint_quote_match_suppresses_rescue():
    query = '"Red Harbour" "Milan" evening cup final weather attendance'
    rows, calls = _search(query, [_item(1, "Attendance and weather at the evening cup final. " * 5)])
    assert rows[0]["_cov"] >= 0.45 and len(calls) == 1


def test_multi_quote_prefers_identifier_and_protects_sparse_head_even_with_stubs():
    query = '"report on the cup final" "PX-57"'
    rows, calls = _search(query, [_item(1, "")], [_item(2, "PX 57"), _item(3, "PX-57.")])
    assert calls[1]["query"] == 'report on the cup final "PX-57"'
    assert [r["title"] for r in rows] == ["1", "2", "3"]


@pytest.mark.parametrize(("number", "alternate"), [
    ("30000", '"30,000"'), ("30,000", "30000"), ("1500000", '"1,500,000"'), ("1,500", "1500"),
])
def test_number_rescue_requires_a_new_url_and_the_exact_number(number, alternate):
    items = [_item(i) for i in range(1, 16)]
    items[0]["snippet"] = f"Totals were 1{number} and {number}0."
    items[-1]["snippet"] = f"The total was {number}."
    rescue = [
        _item(16, number, url="http://www.archive.example/15/#other"),
        _item(17, f"Another year saw 1{number}."),
        _item(18, "Summary", title="Total: " + alternate.strip('"')),
        _item(19, f"Total: {number}."),
        _item(20, f"The total was {number}."),
    ]
    rows, calls = _search(f"total {number} registrations", items, rescue, visible_results=6)
    assert len(calls) == 2
    assert calls[1] == {
        "query": f"total {alternate} registrations", "mode": "realtime", "max_results": 6, "timeout": 2.0,
    }
    assert [r["url"] for r in rows] == [i["url"] for i in [*items[:4], rescue[2], rescue[3], *items[4:]]]


@pytest.mark.parametrize("number", ["30000", "30,000"])
@pytest.mark.parametrize("visible", ["30000", "30,000"])
def test_either_visible_number_format_suppresses_rescue(number, visible):
    _, calls = _search(f"total {number}", [_item(1, title=f"Total: {visible}.")])
    assert len(calls) == 1


@pytest.mark.parametrize("value", ["030000", "3000", "A30000", "30000.25", "3.30000", '"30000"', "‘30,000’"])
def test_number_rescue_skips_non_integer_or_quoted_values(value):
    _, calls = _search(f"total {value}", [])
    assert len(calls) == 1


@pytest.mark.parametrize("query", [
    "PMID 12345678", "zip code 90210", "issue #28123", "site:example.gov/reports/123456",
    "population 90210 ZIP", "sales model No. 123456", "annual report PMID: 12345678",
    "total #28123", "total 123456/7", "total 123456:7", "total 123456-7",
    "sales https://example.gov/reports?id=123456", "sales site:example.gov?q=123456",
    "archive 90210", "ISBN lookup 1234567890", "site:example.gov lookup 123456",
])
def test_number_rescue_skips_identifiers_urls_and_unqualified_five_digit_values(query):
    _, calls = _search(query, [])
    assert [c["query"] for c in calls] == [query]


@pytest.mark.parametrize(("query", "variant"), [
    ("Ryse Son of Rome first month sales 30000", 'Ryse Son of Rome first month sales "30,000"'),
    ("archive 123456", 'archive "123,456"'),
    ("archive 30,000", "archive 30000"),
    ("issue #28123 sold 30000 units", 'issue #28123 sold "30,000" units'),
])
def test_number_rescue_only_reformats_the_count(query, variant):
    _, calls = _search(query, [])
    assert [(c["mode"], c["query"]) for c in calls[1:]] == [("realtime", variant)]


@pytest.mark.parametrize("query", ['"Red Harbour" "Milan" cup final', "total 30000"])
@pytest.mark.parametrize("options", [{"allow_rescue": False}, {"busy": True}, {"api_key": ""}])
def test_rescue_requires_permission_key_and_token_headroom(query, options):
    _, calls = _search(query, [], **options)
    assert len(calls) == 1


def test_rescue_priority_is_single_quote_then_number_then_multiple_quotes():
    _, calls = _search('history of "Red Harbour" 30000 people', [])
    assert [(c["mode"], c["query"]) for c in calls[1:]] == [("realtime", "history of Red Harbour 30000 people")]
    _, calls = _search('"Red Harbour" "Milan" attendance 30000 150000', [])
    assert [(c["mode"], c["query"]) for c in calls[1:]] == [
        ("realtime", '"Red Harbour" "Milan" attendance "30,000" 150000'),
    ]


@pytest.mark.parametrize("query", ['"Milan" "Albion"', '"Milan" "Albion" "Madrid"'])
def test_sparse_joint_match_prevents_rescue(query):
    rows, calls = _search(query, [_item(1, "Albion defeated Milan in the cup final.")])
    assert len(rows) == len(calls) == 1


@pytest.mark.parametrize(("query", "count", "allowed", "expect_rescue"), [
    ('"Red Harbour" cup results', 1, True, False),
    ('"Red Harbour" cup final results', 4, True, True),
    ('"Red Harbour" cup final results', 5, True, False),
    ('"Red Harbour" cup final results', 4, False, False),
])
def test_single_quote_rescue_with_a_visible_match(query, count, allowed, expect_rescue):
    items = [_item(i) for i in range(count)]
    items[0]["snippet"] = "Red Harbour is on the coast."
    _, calls = _search(query, items, allow_rescue=allowed)
    assert [c["mode"] for c in calls] == (["pro", "realtime"] if expect_rescue else ["pro"])


def test_escalation_appends_first_two_independent_realtime_rows_after_all_independent_pro_rows():
    pro = [_item(i) for i in range(1, 16)]
    pro[0]["snippet"] = "Cypress Harbour open days attract crowds."
    pro[2]["snippet"] = pro[1]["snippet"]
    pro[4]["snippet"] = ""
    realtime = [
        _item(20, "A weak result."),
        _item(21, ""),
        _item(22, pro[1]["snippet"]),
        _item(23, "Cypress Harbour was open to the public.", url="https://www.archive.example/1/"),
        _item(24, "Cypress weather forecast."),
        _item(27, "The district gazette."),
        _item(25, "Cypress Harbour held its open house in 1982."),
        _item(26, "The original Cypress Harbour pier opened on Friday."),
    ]
    rows, calls = _search("When did Cypress Harbour open?", realtime, pro, mode="auto")
    assert [c["mode"] for c in calls] == ["realtime", "pro"]
    assert [int(r["title"]) for r in rows] == [1, 2, 4, *range(6, 16), 20, 24, 3, 5]


def test_escalation_keeps_pro_order_when_realtime_has_no_better_evidence():
    realtime = [_item(20, "Cypress forecast."), _item(21, ""), _item(22, "Cypress Harbour open days in district 8.")]
    pro = [_item(i, f"Cypress Harbour open days in district {i}.") for i in range(1, 16)]
    rows, calls = _search("When did Cypress Harbour open?", realtime, pro, mode="auto")
    assert [c["mode"] for c in calls] == ["realtime", "pro"]
    assert [r["title"] for r in rows] == [*map(str, range(1, 16)), "20"]


def test_auto_disables_escalation_along_with_rescue():
    rows, calls = _search("When did Cypress Harbour open?", [_item(1)], [_item(2)], mode="auto", allow_rescue=False)
    assert [c["mode"] for c in calls] == ["realtime"]
    assert [r["title"] for r in rows] == ["1"]


def test_retain_distinct_facts_from_either_field_without_repeating_sentences():
    lead = "The ferry opened a new route to the islands and resumed daily sailings."
    snippet = lead + " Passenger numbers grew throughout the summer." * 10
    fact = "The first captain was Alice Liu in 1987."
    rows, _ = _search("ferry", [
        _item(1, snippet, description=lead + " " + fact),
        _item(2, "Traffic fell after midnight.", description=lead),
        _item(3, lead, description=lead.upper()),
    ])
    first, second, third = sorted(rows, key=lambda r: r["title"])
    for text in (first["snippet"], first["excerpts"][0]):
        assert text.count(lead) == 1 and text.endswith(fact)
    assert len(first["snippet"]) <= 400
    assert second["snippet"].startswith(lead) and second["snippet"].endswith("Traffic fell after midnight.")
    assert third["snippet"] == lead


@pytest.mark.parametrize("snippet", ["Red—Harbour", "Serial 57", "PX57"])
def test_short_unique_evidence_survives_a_generic_description(snippet):
    desc = "The red boat is near the harbour. The serial is 157. " * 10
    rows, _ = _search("archive", [_item(1, snippet, description=desc)], objective='find “Red Harbour”')
    row = rows[0]
    assert row["snippet"].startswith(snippet + "\n\nThe red boat")
    assert len(row["snippet"]) <= 400
    assert row["excerpts"] == [snippet + "\n\n" + desc.strip()]


def test_keep_two_new_facts_without_repeating_or_overflowing_the_snippet():
    lead = "The ferry opened a new route to the islands and resumed daily sailings."
    fact1 = "The ferry opened a new route to the islands in 1987."
    fact2 = "The ferry carries bicycles."
    desc = f"{lead} {fact1} {fact1} {fact2} The captain was Alice Liu."
    rows, _ = _search("bicycles", [_item(1, lead * 8, description=desc)])
    for text in [rows[0]["snippet"], *rows[0]["excerpts"]]:
        assert text.endswith(f"{fact1} {fact2}") and text.count(fact1) == 1
    assert len(rows[0]["snippet"]) <= 400


@pytest.mark.parametrize("excerpts", [False, True])
def test_long_facts_leave_at_least_240_primary_chars_in_snippet(excerpts):
    primary = ("The ferry resumed service to the islands after repairs to the harbour. " * 4)[:277] + "."
    first = "The company bought a new ferry in 1987 to carry passengers between the mainland and the outer islands."
    second = "Captain Alice Liu took command in 1994 and introduced daily crossings during the winter."
    rows, _ = _search("ferry", [_item(1, primary, description=f"{first} {second}")], excerpts=excerpts)
    row = rows[0]
    assert row["snippet"].startswith(primary[:240])
    assert len(row["snippet"]) <= 400 and row["snippet"].endswith(first)
    assert second not in row["snippet"]
    if excerpts:
        assert row["excerpts"] == [f"{primary}\n\n{first} {second}"]


@pytest.mark.parametrize(("excerpt_chars", "top", "rest"), [(1600, 6500, 4500), (7000, 7000, 7000)])
def test_table_passthrough_uses_rank_and_honors_larger_requested_budget(excerpt_chars, top, rest):
    table = "\n".join(f"| DE | {year} | {value} |" for year in range(2000, 2025) for value in range(20))
    items = [_item(i) for i in range(1, 4)] + [
        _item(4, table[:6400].rstrip()), _item(5, table), _item(6, table), _item(7, table[:4400].rstrip()),
    ]
    rows, _ = _search("archive", items, excerpt_chars=excerpt_chars)
    excerpts = {r["title"]: r["excerpts"][0] for r in rows if "excerpts" in r}
    assert excerpts["4"] == items[3]["snippet"]
    assert excerpts["5"] == table[:top]
    assert excerpts["6"] == table[:rest]
    assert excerpts["7"] == items[6]["snippet"]


def test_excerpt_match_requires_coverage_or_an_exact_phrase_not_length():
    objective = '“Red Harbour” final weather trophy winner attendance records stadium sport parade'
    noise = "Library hours are available on the department website. " * 8
    rows, _ = _search("archive", [
        _item(1, noise), _item(2, noise, title="Red-Harbour"), _item(3, "Red Harbour. " + noise),
    ], objective=objective)
    by_id = {r["url"].split("/")[-1]: r for r in rows}
    assert by_id["1"]["excerpts"] and not by_id["1"]["excerpt_matched"]
    for i in ("2", "3"):
        assert by_id[i]["_cov"] < 0.25 and by_id[i]["excerpt_matched"]


@pytest.mark.parametrize("boundary", ["\n", ". "])
def test_late_exact_sentence_moves_up_once_and_other_text_survives(boundary):
    before = "A local account of the season and the officials" + boundary
    fact = "The winner of the trophy was Red—Harbour."
    after = "The crowds lined the route on Saturday."
    text = before * 15 + fact + " " + after
    rows, _ = _search("archive", [_item(1, text)], objective='“Red Harbour”', excerpt_chars=200)
    excerpt = rows[0]["excerpts"][0]
    assert excerpt.startswith(fact) and excerpt.count(fact) == 1
    assert excerpt.count("A local account") == 15 and excerpt.endswith(after)


def test_long_unpunctuated_line_still_exposes_the_exact_phrase_in_budget():
    text = "Records " * 80 + "Red Harbour won the trophy."
    rows, _ = _search("archive", [_item(1, text)], objective='"Red Harbour"', excerpt_chars=160)
    excerpt = rows[0]["excerpts"][0]
    assert "Red Harbour" in excerpt[:160] and excerpt.count("Records") == 80


def test_early_match_keeps_the_original_order():
    text = "Report. Red Harbour won. " + "Attendees cheered. " * 15 + "Red Harbour left."
    rows, _ = _search("archive", [_item(1, text)], objective='"Red Harbour"', excerpt_chars=160)
    assert rows[0]["excerpts"] == [text]


def test_hedge_clock_excludes_local_pacing(monkeypatch):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0.01)

    async def run():
        engine = _client()
        started = asyncio.Event()
        modes = []
        post_once = engine._post_once

        async def observe(url, payload, headers, **options):
            modes.append(payload["mode"])
            started.set()
            return await post_once(url, payload, headers, **options)

        engine._post_once = observe
        engine.client.post = AsyncMock(return_value=httpx.Response(200, json={"results": [_item(1)]}))
        try:
            engine.key.window = 0.04
            engine.key.starts.extend([time.monotonic()] * engine.key.limit)
            search = asyncio.create_task(engine.search("archive"))
            await asyncio.wait_for(started.wait(), 1)
            rows, errors = await asyncio.wait_for(search, 1)
            assert not errors and rows[0]["title"] == "1"
            assert modes == ["pro"]
        finally:
            await engine.close()

    asyncio.run(run())


@pytest.mark.parametrize("dispatched", [True, False])
def test_hedge_fires_after_dispatch_or_absolute_queue_cap_and_joins_loser(monkeypatch, dispatched):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0.01 if dispatched else 60)
    monkeypatch.setattr(keenable, "HEDGE_PRO_CAP_S", 60 if dispatched else 0.01)

    async def run():
        engine = _client()
        calls = []
        cancelled = asyncio.Event()

        async def post(url, *, json, **options):
            calls.append(json["mode"])
            if json["mode"] == "pro":
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return httpx.Response(200, json={"results": [_item(2)]})

        engine.client.post = post
        if not dispatched:
            original = engine._post_once

            async def stall(url, payload, headers, **options):
                if payload["mode"] == "pro":
                    calls.append("pro")
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()
                return await original(url, payload, headers, **options)

            engine._post_once = stall
        try:
            rows, errors = await asyncio.wait_for(engine.search("total 30000"), 1)
            assert not errors and rows[0]["title"] == "2"
            assert calls == ["pro", "realtime"] and cancelled.is_set()
        finally:
            await engine.close()

    asyncio.run(run())


def test_pro_win_retrieves_simultaneous_realtime_exception(monkeypatch):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0)
    unhandled = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda _, ctx: unhandled.append(ctx))
        engine = _client()
        realtime_started = asyncio.Event()

        async def post(url, payload, headers, **kwargs):
            if payload["mode"] == "pro":
                await realtime_started.wait()
                return httpx.Response(200, json={"results": [_item(1)]}), []
            # Wake pro before asyncio.wait gets the realtime completion callback.
            realtime_started.set()
            raise RuntimeError("realtime failed")

        engine._post_once = post
        try:
            rows, errors = await asyncio.wait_for(engine.search("archive"), 1)
            assert not errors and rows[0]["title"] == "1"
        finally:
            await engine.close()

    asyncio.run(run())
    assert not unhandled


def test_slow_multi_quote_pro_still_hedges_with_the_original_query(monkeypatch):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 0)
    query = '"Red Harbour" "Milan" cup final report'
    calls = []

    async def post(url, payload, headers, **kwargs):
        calls.append((payload["mode"], payload["query"]))
        if payload["mode"] == "pro":
            await asyncio.Future()
        return httpx.Response(200, json={"results": [_item(1)]}), []

    async def run():
        engine = _client()
        engine._post_once = post
        try:
            return await asyncio.wait_for(engine.search(query), 1)
        finally:
            await engine.close()

    rows, errors = asyncio.run(run())
    assert not errors and [r["title"] for r in rows] == ["1"]
    assert calls == [("pro", query), ("realtime", query)]


def test_cancellation_during_initial_wait_joins_pro(monkeypatch):
    monkeypatch.setattr(keenable, "HEDGE_PRO_AFTER_S", 60.0)

    async def run():
        started = asyncio.Event()
        cleaned_up = asyncio.Event()

        async def post(url, payload, headers, **kwargs):
            assert payload["mode"] == "pro"
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                cleaned_up.set()

        engine = _client()
        engine._post_once = post
        try:
            search = asyncio.create_task(engine.search("archive", mode="pro"))
            await asyncio.wait_for(started.wait(), 1)
            search.cancel()
            with pytest.raises(asyncio.CancelledError):
                await search
            assert cleaned_up.is_set()
        finally:
            await engine.close()

    asyncio.run(run())


def test_pmc_search_id_is_not_query_evidence():
    response = SimpleNamespace(status=200, body=b'{"esearchresult":{"idlist":["12345"]}}')
    fetcher = SimpleNamespace(get=AsyncMock(return_value=response))
    rows = asyncio.run(scholar.search_scholarly(fetcher, "pediatric cardiology outcomes", ""))
    assert rows == []


def test_pmc_summaries_are_batched_filtered_and_scored_on_real_evidence():
    async def get(url, **kwargs):
        if url.startswith(scholar.PMC_ESEARCH_API):
            data = {"esearchresult": {"idlist": ["PMC123", "124", "125"]}}
        elif url.startswith(scholar.PMC_ESUMMARY_API):
            data = {"result": {
                "123": {"title": "Pediatric cardiology", "authors": [{"name": "Lee M"}],
                        "fulljournalname": "Heart Medicine", "pubdate": "2022"},
                "124": {"title": "Pediatric cardiology", "abstract": "Outcomes improved in follow-up."},
                "125": {"title": "Pediatric cardiology outcomes", "summary": "   "},
            }}
        elif url.startswith(scholar.OPENALEX_API):
            data = {"results": [{"title": "Pediatric cardiology", "id": "https://example.org/oa"}]}
        else:
            data = {"message": {"items": [{"title": ["Pediatric cardiology"], "DOI": "10.1000/blank"}]}}
        return SimpleNamespace(status=200, body=json.dumps(data).encode())

    fetcher = SimpleNamespace(get=AsyncMock(side_effect=get))
    q = "pediatric cardiology outcomes"
    rows = asyncio.run(scholar.search_scholarly(fetcher, q, ""))
    assert fetcher.get.await_count == 4
    assert [r["snippet"] for r in rows] == ["Outcomes improved in follow-up.", "Lee M | Heart Medicine | 2022"]
    assert rows[0]["excerpts"] == [rows[0]["snippet"]]
    assert rows[1]["url"].endswith("/PMC123/") and rows[1]["_cov"] == 0.6667
    assert all(q not in r["snippet"].casefold() for r in rows)


def test_half_an_emoji_from_keenable_cannot_reach_a_reply_or_the_cache():
    ks = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True))
    item = json.loads(r'{"url": "https://example.com/a", "title": "Cut \ud83d", "snippet": "A long snippet cut \ud83d", "published_at": "\ud83d"}')
    rows = ks._parse_items([item], focus_obj="cut", excerpts=True, excerpt_chars=2200, seen_keys=set())
    assert rows and json.dumps(rows, ensure_ascii=False).encode()


def test_connections_stuck_in_the_proxy_are_replaced():
    async def run():
        seen, stall = 0, True

        async def proxy(reader, writer):
            nonlocal seen
            await reader.readuntil(b"\r\n\r\n")
            seen += 1
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            if stall:  # tunnel open, TLS never answered
                await reader.read()
                await asyncio.sleep(5)
            writer.close()

        server = await asyncio.start_server(proxy, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        engine = keenable.KeenableSearch(Settings(egress_proxy=f"http://127.0.0.1:{port}"))
        url = "https://keenable.example/search"
        calls = [asyncio.create_task(engine.client.post(url, timeout=5)) for _ in range(32)]
        while seen < 32:
            await asyncio.sleep(0.01)
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        stall = False
        await engine._post_once(url, {}, {}, api_key="", timeout=0.3)
        await engine._post_once(url, {}, {}, api_key="", timeout=0.3)
        server.close()
        return seen

    assert asyncio.run(run()) > 32


def test_a_redirect_cannot_leave_the_allowed_sites(tmp_path):
    from retrieval.service import Service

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
    from retrieval.cache import Cache

    async def go():
        cache, sent = Cache(str(tmp_path / "c.db"), 1 << 20, "v"), []
        for key in ("a", "a", "b"):
            engine = keenable.KeenableSearch(Settings(egress_proxy="", keenable_enabled=True, keenable_api_key=key), cache)

            async def post(url, json, headers, timeout, key=key):
                sent.append(key)
                return httpx.Response(200, json={"results": [{"url": f"https://{key}.example/x", "title": "t", "description": "d"}]})

            engine.client.post = post
            await engine.search("some words", max_results=5)
            await engine.client.aclose()
        return sent
    assert asyncio.run(go()) == ["a", "b"]
