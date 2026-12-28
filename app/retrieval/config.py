"""Settings, all overridable by environment variables of the same name (upper case)."""

import os
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Settings:
    searxng_url: str = "http://searxng:8080"
    # Explicit allowlist, each engine checked by a relevance canary before serving general
    # searches. Several independent upstreams, so one engine's CAPTCHA or rate limit can't fail a
    # query, and queries fan out across distinct families with per-engine pacing.
    searxng_text_engines: str = "duckduckgo web,yandex,yahoo"
    # Optional browser rendering (the compose `render` profile): the DevTools address of a headless
    # Chromium. Empty = off: pages that need JavaScript come back `incomplete`, for the agent's own browser.
    browser_url: str = ""
    crawl4ai_url: str = ""  # replaced by browser_url; read only to say so
    # Optional: when a page is gone or its host is down, read the Internet Archive's latest copy and
    # say so. Off by default because it tells archive.org which dead URLs are being read.
    archive_fallback: bool = False
    # Every outbound fetch of a user-supplied URL goes through this proxy (smokescreen), which
    # refuses private, loopback, link-local, CGNAT (tailnet) and other non-public addresses.
    egress_proxy: str = "http://smokescreen:4750"
    data_dir: str = "/data"

    # DDGS, news only: dates for SearXNG's undated news and a second news source when SearXNG
    # fails. Explicit backends only (no `auto`). Engines SearXNG just reported refusing us are
    # skipped. Its text backends were dropped on 2026-10-30: from the hub they returned nothing or
    # only the first word of a query, and callers can decide how to handle failed general queries.
    ddgs_news_backends: str = "duckduckgo,bing"
    ddgs_cooldown: float = 300.0  # after DDGS reports a rate limit, skip it this long

    # Cache lifetimes, seconds. Every result says when it was retrieved and whether it was cached;
    # fresh=true bypasses the cache.
    search_ttl: int = 900
    news_ttl: int = 300
    degraded_ttl: int = 60  # results while some engines are down: real, but worth retrying soon
    page_ttl: int = 900  # continuation reads see the same snapshot; content_sha256 shows a change
    robots_ttl: int = 86400
    error_ttl: int = 300  # 404/410 and incomplete reads; transient failures are never cached
    cache_max_mb: int = 2048

    # Budgets. Our politeness policy, not upstream entitlements; tune from measurements.
    search_concurrency: int = 24  # concurrent SearXNG calls; per-engine semaphores control burst
    search_interval: float = 0.02  # base minimum seconds between starts to the same engine
    wikipedia_fast_path: bool = True  # parallel MediaWiki API fast-path when excerpts=True
    keenable_enabled: bool = False  # opt in to Keenable (keyless public or optional API key)
    keenable_api_key: str = ""  # optional free-tier key (100k req/mo); empty uses keyless public endpoint
    keenable_public_fallback: bool = False  # key out of credits or refused -> use the keyless public pool
    # Use the public pool before the key, which then pays for overflow, bursts, hedges and rescues only.
    keenable_public_first: bool = False
    keenable_mode: str = "auto"  # auto (single-hop questions -> realtime + pro escalation; keyword/agent/multi-hop -> pro) | pro | realtime
    keenable_hedge_enabled: bool = True  # race slow keyed Pro against realtime
    keenable_rescue_enabled: bool = True  # query variants and automatic Pro escalation
    fused_branch_reserve: bool = False  # opt-in: reserve speculative reads for slower subqueries
    fetch_concurrency: int = 24
    host_concurrency: int = 1  # simultaneous requests to one host
    domain_interval: float = 1.0  # minimum seconds between request starts to one host
    max_pending: int = 128  # fetches waiting beyond this fail fast with `busy`
    render_concurrency: int = 2
    retries: int = 1  # at most one retry (5xx, 429 within retry_after_cap, dropped connection)
    retry_after_cap: float = 15.0

    # Timeouts, seconds.
    search_timeout: float = 8.0
    fetch_timeout: float = 20.0  # for the whole download, redirects included
    slow_fetch_timeout: float = 60.0  # the same for a download that is still arriving
    pdf_fetch_timeout: float = 60.0  # the same for a PDF over max_bytes
    render_timeout: float = 30.0

    max_bytes: int = 15 * 1024 * 1024
    pdf_max_bytes: int = 64 * 1024 * 1024
    # All downloaded bodies in memory together, including those waiting for a parser; past it reads
    # fail fast with `busy`. Room for one full batch of the largest pages plus one large PDF.
    max_held_bytes: int = 384 * 1024 * 1024
    max_urls: int = 20
    max_queries: int = 8
    max_chars: int = 40_000
    thin_chars: int = 200  # below this a page with little text and lots of script needs a browser
    article_keep_ratio: float = 0.3  # article extraction keeping less than this of the page -> use the page
    hub_link_share: float = 0.3  # page text that is this much link text is a list/hub -> use the page
    respect_robots: bool = True
    robots_token: str = "web-retrieval"


def load() -> Settings:
    values = {}
    for f in fields(Settings):
        raw = os.environ.get(f.name.upper())
        if raw is None:
            continue
        if f.type is bool or f.type == "bool":
            values[f.name] = raw.strip().lower() in ("1", "true", "yes", "on")
        elif f.type in (int, "int"):
            values[f.name] = int(raw)
        elif f.type in (float, "float"):
            values[f.name] = float(raw)
        else:
            values[f.name] = raw
    return Settings(**values)
