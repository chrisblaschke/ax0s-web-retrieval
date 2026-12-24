"""Offline regressions for real-world reads, storage and response projection."""

import asyncio
import gzip
import hashlib
import json
import os
import random
import threading
import zlib
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest

from retrieval import content, content_detection, server, service_read
from retrieval.cache import Cache
from retrieval.config import Settings
from retrieval.net import Response
from retrieval.search import result
from retrieval.service import Service

URL = "https://example.org/paper"
ARXIV = "https://arxiv.org/abs/2301.12345"
HTML = (
    '<html><body><main><h1>Telemetry</h1><article>'
    + ''.join(f'<p>Observation {i}. {"Mercury telemetry confirmed the orbital parameters. " * 6}</p>' for i in range(4))
    + '</article><a href="/data">Data archive</a></main></body></html>'
).encode()


@pytest.fixture
def svc(tmp_path, monkeypatch):
    gateway = Service(Settings(data_dir=str(tmp_path), respect_robots=False, wikipedia_fast_path=False))
    monkeypatch.setattr(server, "svc", gateway)
    gateway.fetcher.robots_allows = AsyncMock(return_value=True)
    gateway.fetcher.get = AsyncMock(side_effect=AssertionError("unexpected network request"))
    yield gateway
    asyncio.run(gateway.close())
    gateway.cache.db.close()


async def post(tool, **payload):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
        response = await client.post(f"/v1/{tool}", json=payload)
        assert response.status_code == 200
        return response.json()


@pytest.mark.parametrize("fmt", ["page", "article"])
@pytest.mark.parametrize("source", ["arxiv", "no-store", "oversized"])
def test_alternate_html_view_needs_only_one_fetch(svc, monkeypatch, source, fmt):
    url = ARXIV if source == "arxiv" else URL
    target = url.replace("/abs/", "/html/")
    if source == "oversized":
        monkeypatch.setattr(service_read, "RAW_CACHE_MAX", len(HTML) - 1)
    headers = {"cache-control": "private, no-store"} if source == "no-store" else {}
    svc.fetcher.get = AsyncMock(return_value=Response(target, target, 200, "text/html", HTML, headers))
    auto, _ = content.extract_html(HTML, target)
    assert auto["variants"]["page"] is None  # The exact lazy path that used to crash.
    doc = asyncio.run(post("read", urls=[url], format=fmt))["results"][0]
    assert doc["outcome"] == "ok" and doc["final_url"] == target
    assert doc["content"] == (content.page_markdown(HTML, target) if fmt == "page" else auto["content"])
    assert svc.fetcher.get.await_count == 1 and svc.fetcher.get.await_args.args[0] == target
    assert svc.cache.get("raw", f"{url}|0") is None
    if source == "no-store" or fmt == "article":
        assert svc.cache.get("doc", url) is None
    else:
        assert svc.cache.get("doc", url)["content"] == auto["content"]


@pytest.mark.parametrize("url", [ARXIV, URL])
def test_warm_page_after_auto_without_raw_html(svc, monkeypatch, url):
    target = url.replace("/abs/", "/html/")
    if url == URL:
        monkeypatch.setattr(service_read, "RAW_CACHE_MAX", len(HTML) - 1)
    svc.fetcher.get = AsyncMock(return_value=Response(target, target, 200, "text/html", HTML))
    auto = asyncio.run(post("read", urls=[url]))["results"][0]
    assert svc.cache.get("raw", url + "|0") is None
    page = asyncio.run(post("read", urls=[url], format="page"))["results"][0]  # kept with the document
    assert page["backend"] == "page-markdown" and page["cached"]
    assert page["content"] == content.page_markdown(HTML, target) != auto["content"]
    # The abstract page is asked for the paper's dates and versions, which this one doesn't have.
    assert [call.args[0] for call in svc.fetcher.get.await_args_list] == ([target] if url == URL else [target, url])
    assert svc.cache.get("doc", url)["content"] == auto["content"]


@pytest.mark.parametrize("fmt", ["page", "article"])
def test_warm_native_and_missing_views_do_not_refetch(svc, fmt):
    svc.cache.set("doc", ARXIV, {"content": "Full paper", "backend": "arxiv-html", "variants": {}}, 60)
    svc.cache.set("doc", URL, {"content": None, "backend": "native-markdown", "variants": {}}, 60)
    docs = asyncio.run(svc.read([ARXIV, URL], format=fmt))["results"]
    assert [(d["content"], d["backend"]) for d in docs] == [("Full paper", "arxiv-html"), ("", "native-markdown")]
    svc.fetcher.get.assert_not_called()


def test_warm_article_after_auto_without_raw_html_refetches_without_polluting_cache(svc, monkeypatch):
    blocks = "".join(f"<pre><code>val_{i} = {i} * 2</code></pre>" for i in range(45))
    code_html = f"<html><head><title>Code Guide</title></head><body><article><h1>Code Guide</h1><p>{'Prose sentence about code. ' * 25}</p>{blocks}</article></body></html>".encode()
    monkeypatch.setattr(service_read, "RAW_CACHE_MAX", len(code_html) - 1)
    svc.fetcher.get = AsyncMock(return_value=Response(URL, URL, 200, "text/html", code_html))
    auto = asyncio.run(post("read", urls=[URL]))["results"][0]
    assert auto["backend"] == "page-markdown"
    assert svc.cache.get("doc", URL)["variants"]["article"] is None
    assert svc.cache.get("raw", URL + "|0") is None
    art = asyncio.run(post("read", urls=[URL], format="article"))["results"][0]
    assert art["backend"] == "trafilatura" and art["cached"] is False
    assert art["content"] != auto["content"]
    assert svc.fetcher.get.await_count == 2
    assert svc.cache.get("doc", URL)["backend"] == "page-markdown"
    assert svc.cache.get("doc", URL)["content"] == auto["content"]


@pytest.mark.parametrize("policy", ["no-store", "public"])
def test_page_and_auto_share_cold_fetch_not_transient_html(svc, policy):
    svc.fetcher.get = AsyncMock(return_value=Response(URL, URL, 200, "text/html", HTML, {"cache-control": policy}))

    async def run():
        return await asyncio.gather(svc.read([URL]), svc.read([URL], format="page", compact=True))

    auto, page = (r["results"][0] for r in asyncio.run(run()))
    assert svc.fetcher.get.await_count == 1 and svc.counts["singleflight.shared"] == 1
    assert auto["content"] != page["content"] == content.page_markdown(HTML, URL)
    assert "_page_source" not in auto and "_page_source" not in page
    cached = svc.cache.get("doc", URL)
    if policy == "public":
        assert "_page_source" not in cached and cached["variants"]["page"] == page["content"]
        assert asyncio.run(svc.read([URL], format="page"))["results"][0]["content"] == page["content"]
        assert svc.fetcher.get.await_count == 1
    else:
        assert cached is None and svc.cache.get("raw", URL + "|0") is None


def test_cached_article_strips_xml_and_keeps_auto(svc, monkeypatch):
    svc.cache.set("doc", URL, {"content": "page", "backend": "page-markdown", "variants": {"article": None}}, 60)
    xml = '<?xml version="1.0" encoding="UTF-8"?>'
    svc.cache.set("raw", URL + "|0", {"final_url": URL, "html": xml + "<html>body</html>"}, 60)
    monkeypatch.setattr(content, "_trafilatura_text", lambda html, url: html)
    assert asyncio.run(svc.read([URL], format="article"))["results"][0]["content"] == "<html>body</html>"
    assert asyncio.run(svc.read([URL]))["results"][0]["content"] == "page"
    svc.fetcher.get.assert_not_called()


def test_one_bad_shape_or_variant_does_not_abort_http_batch(svc, monkeypatch):
    shape = svc._shape
    calls = Counter()

    async def get(url, **kwargs):
        calls[url] += 1
        return Response(url, url, 200, "text/html", HTML) if url.endswith("variant") else Response(
            url, url, 200, "text/markdown", b"# Good evidence"
        )

    def fail_shape(doc, *args, **kwargs):
        if doc["url"].endswith("shape"):
            raise ValueError("shape error")
        return shape(doc, *args, **kwargs)

    def fail_variant(*args):
        raise ValueError("variant error")

    svc.fetcher.get = get
    monkeypatch.setattr(svc, "_shape", fail_shape)
    monkeypatch.setattr(content, "page_markdown", fail_variant)
    urls = [URL + suffix for suffix in ("/shape", "/variant", "/ok")]
    bad, variant, good = asyncio.run(post("read", urls=urls, format="page"))["results"]
    assert bad["error"]["kind"] == variant["error"]["kind"] == "internal_error"
    assert "shape error" in bad["error"]["message"] and "variant error" in variant["error"]["message"]
    assert good["outcome"] == "ok" and good["content"] == "# Good evidence"
    assert calls == Counter(urls)


def test_doc_and_raw_writes_and_large_focus_are_off_loop(svc, monkeypatch):
    main = threading.get_ident()
    threads = {}
    store = svc.cache.set
    shape = svc._shape

    def writing(ns, *args):
        threads[ns] = threading.get_ident()
        return store(ns, *args)

    def shaping(*args, **kwargs):
        threads["shape"] = threading.get_ident()
        return shape(*args, **kwargs)

    monkeypatch.setattr(svc.cache, "set", writing)
    monkeypatch.setattr(svc, "_shape", shaping)
    body = HTML.replace(b"</article>", b"<p>" + b"Mercury telemetry. " * 4000 + b"</p></article>")
    svc.fetcher.get = AsyncMock(return_value=Response(URL, URL, 200, "text/html", body))
    doc = asyncio.run(svc.read([URL], format="page", objective="Mercury", max_chars=2200))["results"][0]
    assert 64_000 <= doc["chars_total"] < 200_000
    assert set(threads) == {"doc", "raw", "shape"} and main not in threads.values()


def test_variant_round_trip_and_old_rows(tmp_path):
    cache = Cache(str(tmp_path / "docs.db"), 10)
    text = random.Random(17).randbytes(90_000).hex()
    doc = {"content": text, "variants": {"page": text, "article": None, "other": "other"}}
    old = zlib.compress(json.dumps(doc).encode(), 1)
    cache.set("doc", "key", doc, 60)
    blob = cache.db.execute("select v from kv").fetchone()[0]
    assert len(blob) < len(old) * 0.55
    assert json.loads(zlib.decompress(blob))["variants"] == {"page": True, "article": None, "other": "other"}
    assert doc["variants"]["page"] == text and cache.get("doc", "key") == doc
    cache.db.execute("update kv set v=?", (old,))
    assert cache.get("doc", "key") == doc
    cache.db.close()


@pytest.mark.parametrize("method", ["purge", "clear"])
def test_reclaim_shrinks_sqlite_and_wal(tmp_path, method):
    path = tmp_path / "cache.db"
    wal = tmp_path / "cache.db-wal"
    cache = Cache(str(path), 10)
    assert cache.db.execute("pragma auto_vacuum").fetchone() == (2,)
    for i in range(8):
        cache.set("raw", str(i), random.Random(i).randbytes(250_000).hex(), 60)
    cache.db.execute("pragma wal_checkpoint(passive)").fetchone()
    before = path.stat().st_size
    assert before > 2_000_000 and wal.stat().st_size > 0
    cache.db.execute("update kv set expires=0")
    assert getattr(cache, method)() == 8
    assert cache.stats()["rows"] == 0 and cache.db.execute("pragma freelist_count").fetchone() == (0,)
    assert path.stat().st_size < 100_000 and wal.stat().st_size == 0
    cache.db.close()


def test_eviction_counts_uncheckpointed_live_pages_only(tmp_path):
    cache = Cache(str(tmp_path / "cache.db"), 1)
    for i in range(4):
        cache.set("raw", str(i), random.Random(i).randbytes(245_000).hex(), 60)
    assert cache.purge() == 1
    assert cache.present("raw", list("0123")) == set("123")
    assert cache.purge() == 0
    cache.db.close()


def test_access_wall_prefilter_matches_original():
    cases = [b"", b"only a password", b'"ISAccessibleForFree" : "False"', b'isAccessibleForFree:false',
             b"<TITLE class=x>\nSIGN in </", b"<h1> Login </", b"<input type=password>",
             b"<h1" + b" " * 1024 + b">Sign in</", b"<h1" + b" " * 1025 + b">Sign in</",
             b"loginlogin to view", b"login.signup to read", b"sign in.sign in to read", b"\xfflogin to see"]
    for phrase in (b"LogIN", b"Logged\tIN", b"SigneD in", b"sign in", b"SUBSCRIBE"):
        for gap in (b"", b"!" * 48, b"!" * 49, b".", b" " * 5000):
            cases.extend([phrase + gap + b" to VIEW", b"x" + phrase + gap + b" to read", phrase + gap + b" to accessX"])
    for raw in cases:
        assert content_detection._access_wall(raw) == bool(content_detection.ACCESS_WALL_NO_PASS.search(raw)), raw


def test_native_markdown_frozen_parity():
    # SHA-256 of the ordered per-body digests from 95de564, plus indentation kept in code blocks
    # and headings kept on pages without a container, and without links to a "#ref" on the bare host. The optional external
    # public panel uses the benchmark's key order; it contains no Track 1 inputs.
    root = Path(__file__).parent / "fixtures" / "html"
    urls = json.loads((root / "urls.json").read_text())
    frozen = [(gzip.decompress((root / f"{k}.html.gz").read_bytes()), urls[k]) for k in sorted(urls)]

    def fingerprint(pages):
        hashes = hashlib.sha256()
        for raw, url in pages:
            body = content.extract_html(raw, url)[0]["content"].encode()
            cleaned = content.markdown_doc(body)["content"]
            hashes.update(hashlib.sha256(cleaned.encode()).digest())
        return hashes.hexdigest()

    assert fingerprint(frozen) == "87f7e54ccedbeb055a2ee2d44b579153fa5daf348f46c963dbfa964b64fe83b3"
    if panel := os.getenv("RETRIEVAL_REAL_PANEL"):
        paths = {f"{group}/{p.stem}": p for group in ("w2_real_extraction", "w3_clean_focus")
                 for p in (Path(panel) / group / "public").glob("*.html") if not p.stem.endswith("-robots")}
        keys = sorted(paths, key=lambda k: hashlib.sha256(k.encode()).digest())[:36]
        assert len(keys) == 36
        pages = [(paths[k].read_bytes(), json.loads(paths[k].with_suffix(".json").read_text())["url"]) for k in keys]
        assert fingerprint(pages) == "6c958696f859b8a1141acafe645e323b9ac38ff5d177d20dd05db055540d60b0"


def test_mcp_compact_keeps_native_quota_and_source(svc, monkeypatch):
    url = "https://stackoverflow.com/questions/123456/example"
    native = AsyncMock(return_value={"content": "Question and answer", "quota_remaining": 42})
    monkeypatch.setattr(service_read.sources, "stackexchange", native)
    doc = asyncio.run(server.web_read([url], format="article", compact=True))["results"][0]
    assert doc["content"] == "Question and answer" and doc["backend"] == "stackexchange-api"
    assert doc["route"][0]["quota_remaining"] == 42 and "final_url" not in doc
    svc.fetcher.get.assert_not_called()
    row = result(URL, "Evidence", "Fact", "keenable", ["keenable"], None)
    row.update(excerpts=["Fact and context"])
    svc._search_uncached = AsyncMock(return_value={"outcome": "ok", "results": [row], "route": []})
    item = asyncio.run(server.web_search(["Evidence"], compact=True))["queries"][0]["results"][0]
    assert "snippet" not in item and item["source"] == "example.org" and item["excerpts"] == row["excerpts"]


def test_compact_read_projection_and_navigation(svc, monkeypatch):
    text = "\n\n".join(f"## Experiment {i}\n\nMercury telemetry confirmed the orbital parameters for trial {i}." for i in range(50))
    svc.cache.set("doc", URL, {"content": text, "canonical_url": URL, "final_url": URL, "backend": "native-markdown"}, 60)
    monkeypatch.setattr(service_read, "ms", lambda start: 0)

    def read(**kwargs):
        return asyncio.run(post("read", urls=[URL], max_chars=2200, **kwargs))["results"][0]

    objective = "Mercury telemetry"
    full = read(objective=objective)
    assert full["focused"] and full["headings"]
    assert json.dumps(full) == json.dumps(read(objective=objective, compact=False))
    compact = read(objective=objective, compact=True)
    assert compact == {k: v for k, v in full.items() if k not in {"canonical_url", "final_url", "headings"}}
    assert read(compact=True)["headings"]
    assert read(objective=objective, compact=True, offset=10)["headings"]
    assert read(objective=objective, compact=True, section="nonexistent")["headings"]
    assert read(objective=objective) == full


def test_compact_search_preserves_distinct_text_and_shared_results(svc):
    rows = [result(URL + str(i), "Experiment", snippet, "keenable", ["keenable"], None)
            for i, snippet in enumerate(("Mercury   telemetry", "Mercury Telemetry", "Mars"))]
    for row in rows:
        row.update(final_url=row["url"], excerpts=["Data: Mercury", "telemetry recorded."])
    rows[-1].update(final_url=URL + "/redirected", canonical_url=URL + "/redirected")
    svc._search_uncached = AsyncMock(return_value={"outcome": "ok", "results": rows, "route": []})

    async def search(**kwargs):
        return (await post("search", queries=["Mercury"], **kwargs))["queries"][0]["results"]

    async def run():
        full, compact = await asyncio.gather(search(), search(compact=True))
        assert json.dumps(full) == json.dumps(await search(compact=False))
        assert svc._search_uncached.await_count == 1
        for i, (original, projected) in enumerate(zip(full, compact, strict=True)):
            removed = {"canonical_url"}
            if i < 2:
                removed.add("final_url")
            if i == 0:
                removed.add("snippet")
            assert projected == {k: v for k, v in original.items() if k not in removed}
        assert compact[2]["final_url"] == URL + "/redirected"
        assert "snippet" in full[0] and full[0]["engines"] == ["keenable"]

    asyncio.run(run())
