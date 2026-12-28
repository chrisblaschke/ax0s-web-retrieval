# ax0s-web-retrieval

[![CI](https://github.com/chrisblaschke/ax0s-web-retrieval/actions/workflows/ci.yml/badge.svg)](https://github.com/chrisblaschke/ax0s-web-retrieval/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Self-hosted web search, page reading, and structured field extraction for AI agents. The default stack runs locally with Docker Compose at $0 in search or scraping API fees, with no LLM inside the gateway and no headless browser by default (both are optional).

Agents connect over HTTP (`/v1/*`) or Streamable HTTP MCP (`/mcp`).

[Source and issues](https://github.com/chrisblaschke/ax0s-web-retrieval) · [Read-only mirror of `main` and tags](https://github.com/ax0s-io/ax0s-web-retrieval)

```text
agents -> gate (socat, 127.0.0.1:8890) -> app (FastAPI + FastMCP) -> searxng (metasearch)
                                                                  -> smokescreen -> web pages, Wikipedia MediaWiki,
                                                                                    OpenAlex / CrossRef / NIH PMC (public IPs only)
```

## Quickstart

Requires Docker with Docker Compose. The examples use `curl` and `jq`. No API keys are needed for the default self-hosted stack.

```sh
git clone https://github.com/chrisblaschke/ax0s-web-retrieval.git
cd ax0s-web-retrieval
docker compose up -d
```

Verify health once SearXNG finishes warming up (about 10 seconds):

```sh
curl -s http://127.0.0.1:8890/health | jq
```

Search with parallel query-focused page excerpts:

```sh
curl -s http://127.0.0.1:8890/v1/search \
  -H 'content-type: application/json' \
  -d '{"queries": ["sqlite wal mode checkpoints"], "max_results": 5, "excerpts": true}' | jq
```

Read a URL as clean Markdown:

```sh
curl -s http://127.0.0.1:8890/v1/read \
  -H 'content-type: application/json' \
  -d '{"urls": ["https://sqlite.org/wal.html"], "section": "Overview", "max_chars": 4000}' | jq
```

Extract exact fields or tables with CSS or XPath selectors:

```sh
curl -s http://127.0.0.1:8890/v1/extract \
  -H 'content-type: application/json' \
  -d '{"url": "https://quotes.toscrape.com/", "fields": {"quotes": ".quote .text::text", "authors": "//small[@class=\"author\"]"}}' | jq
```

Connect an MCP client to `http://127.0.0.1:8890/mcp`:

```json
{
  "mcpServers": {
    "web-retrieval": {
      "type": "http",
      "url": "http://127.0.0.1:8890/mcp"
    }
  }
}
```

For any deployment reachable beyond localhost, copy `.env.example` to `.env`, generate a random `SEARXNG_SECRET` with `openssl rand -hex 32`, and set `ALLOWED_HOSTS` to the hostnames clients will use.

## What is in v0.3.0

- **Ask one document directly:** `site:host/path words` with excerpts now opens that page or file and returns it first, whole when it fits. JSON records stay on one line so values keep their labels.
- **Faster self-hosted search:** eight queries at once dropped from a median of 1.9 s to 0.7 s on recorded engine answers, and a full self-hosted answer is now `ok` instead of `degraded`.
- **More pages open:** of 825 addresses that had failed before, 398 now read in full, up from 306. Papers a publisher refuses come from a public copy when Unpaywall lists one.
- **Fewer Keenable credits:** near-identical requests share one upstream answer, and the keyless pool can go first (`KEENABLE_PUBLIC_FIRST`).
- **Cleaner Markdown:** quotes keep their `>` marks, words after bold text keep their space, and links to another part of the same page become plain text.
- **Steadier memory:** the app hands memory back to the system every hour.
- **Current dependencies:** Python 3.15 and current libraries, which clears 11 published vulnerabilities in the previous lock file, four of them in `orjson` with no fix yet. Smokescreen now comes from its official v1.0.1 image, so nothing is compiled from Go source.

Upgrading: run `git pull && docker compose up -d --build`. Your `.env` keeps working. Tests and local runs outside Docker now need Python 3.15.

## What is in v0.2.1

- **Structured RSS and Atom feed parsing:** bounded XML parsing extracts titles, publication dates, links, and summaries from RSS/Atom feeds while keeping XML-declared XHTML routed through HTML extraction.
- **Cross-backend `site:host/path` scope enforcement:** filters search results against `site:` host and path scopes across backends before ranking and speculative excerpt reads.
- **Resolve-once IP-pinned direct-egress SSRF dialer:** pins direct HTTP and `robots.txt` fetches to validated public IP addresses on every redirect hop (preserving redirect query strings) to close DNS-rebinding gaps when running without Smokescreen.
- **Straggler deadlines and read-stage timings:** bounds slow companion search backends once useful coverage arrives, reports backend outages cleanly, and records fetch, extraction, and selector timings on existing read and extract routes.
- **Cohesive module splits:** separates `service.py`, `content.py`, and `multihop.py` into focused sibling modules behind stable facades with no public API changes.

## What is in v0.2.0

- **Deterministic multi-hop follow-up search (when `KEENABLE_ENABLED=true`):** local evidence planning inspects primary search results and issues bounded follow-up Wikipedia or web lookups when a multi-step question has a witnessed bridge entity and a predicate gap, without any LLM inside the gateway.
- **Structured, CSV, footnote, table, and release-year recovery:** keeps complete CSV/TSV rows, Markdown tables, footnotes, and release/vintage sections intact when focusing long pages.
- **Query-focused excerpt budgeting with qualification preservation:** allocates per-rank excerpt budgets while keeping footnotes, exceptions, errata, code blocks, and tables atomic instead of splitting them mid-clause.
- **Site echo-spam filtering:** drops low-value pages whose title or URL merely echoes the raw query string.
- **Wrapped-URL domain exclusions:** unwraps proxy and archive URLs (such as `r.jina.ai`, `web.archive.org`, and query-parameter redirectors) before applying `exclude_domains`.
- **Parallel Wikipedia and scholarly lane:** queries Wikipedia MediaWiki plus OpenAlex, CrossRef, and NIH PubMed Central in parallel with SearXNG when a query matches encyclopedic or scholarly cues, at $0 API cost.
- **Optional third-party Keenable backend (off by default):** `KEENABLE_ENABLED` now defaults to `false` in `v0.2.0` so the stack stays 100% self-hosted unless you opt in. Setting `KEENABLE_ENABLED=true` in `.env` sends general search queries to Keenable's third-party API (`api.keenable.ai`, keyless public endpoint or with `KEENABLE_API_KEY`) using `auto` routing, hedging, and rescue, with automatic fallback to SearXNG. Existing deployments that relied on the previous default must set `KEENABLE_ENABLED=true` explicitly.

## Benchmarks

[Methods, results and reproduction commands](benchmarks/README.md). The gateway ran without a paid search API, LLM or browser. Track 3 used an external Haiku reader and grader.

- **Article extraction (Dec 21, 2026):** On 181 Scrapinghub pages, the [saved run](benchmarks/results/track1_scrapinghub_181.json) scored **0.9715** plain-text F1 (#1/35) and 0.9178 with Markdown links intact. The gaps to archived AutoExtract and `rs_trafilatura` (both 0.9700) were too small to distinguish statistically.
- **Blind extraction checks (Dec 21):** [WebMainBench and WCXB](benchmarks/README.md#blind-extraction-checks-dec-21-2026) scored 0.4513 overall and 0.8711 plain-text F1 on the 372 WCXB pages absent from development (0.8599 on all 511).
- **Later development results:** [The Dec 22 update](https://github.com/chrisblaschke/ax0s-web-retrieval/commit/4e1e73072f987a45df30c4bae28e95c497ab4e95) reported 0.9716 on Scrapinghub, 0.4530 on WebMainBench and 0.8727 on those 372 WCXB pages (0.8611 on all 511). These are not the Dec 21 scores.
- **Live scraping (WebCrawlerAPI):** With robots rules on, the Dec 21 run at `1367677` returned 625/867 pages (621/806 on the upstream filtered subset). F1 ranked **#1/8 on each scraper's own successes** (0.6263) but **#6/8 across all 867 URLs** (0.4515, failures scored zero). The checked-in Dec 10 run at `61cfccd` returned 628/867 and scored 0.6282 and 0.4550 respectively.
- **Research questions (948, up to 10 searches each):** with the optional Keenable backend, 71.8% correct on Dec 22, level with Parallel's published 71.5%, at a median 0.32 s per search. The gateway adds no measurable accuracy to Keenable's own API here. Fully self-hosted, it scored about 40% correct and supported on a 150-question sample. Details and limits are in [`benchmarks/README.md`](benchmarks/README.md).
- **Search QA (2,182 questions):** The Dec 10 run at `61cfccd` had supported answers on **62.9% of all questions (#7/11)**: 90.9% on SimpleQA Verified, 81.8% on FreshQA and 20.8% on FRAMES. Among answers graded correct, source support ranked #1/11 on SimpleQA (100.0%) and FreshQA (93.9%), but #5/11 pooled (96.96%). The comparison uses November Haiku rereads and regrades, not simultaneous searches.

## API and MCP tools

All three tools are exposed on both HTTP (`/v1/search`, `/v1/read`, `/v1/extract`) and MCP (`web_search`, `web_read`, `web_extract`). Every response includes an explicit `outcome` (`ok`, `degraded`, `empty`, `incomplete`, or `failed`), a `route` trace explaining each step, and a prompt-injection warning banner marking web text as untrusted data.

| Endpoint / MCP tool | Purpose | Key options |
|---|---|---|
| `POST /v1/search` (`web_search`) | Self-hosted SearXNG metasearch, parallel Wikipedia MediaWiki API + OpenAlex/CrossRef/NIH PMC scholarly lane, optional multi-query `fuse`, cleaned query-focused excerpts, and optional third-party Keenable backend (with deterministic multi-hop follow-ups) when `KEENABLE_ENABLED=true` | `queries`, `objective`, `mode` (`general` or `news`), `max_results`, `time_range`, `start_date`, `end_date`, `region`, `excerpts`, `excerpt_chars`, `max_total_chars`, `include_domains`, `exclude_domains`, `fuse`, `fresh` |
| `POST /v1/read` (`web_read`) | Fetch up to 20 URLs concurrently as clean Markdown, preserving articles, hub/list pages, native Markdown, JSON, CSV/TSV, PDFs (scans through local OCR), Office documents, EPUB, notebooks, GitHub files and listings, arXiv HTML, PubMed and PubMed Central, and StackExchange answers | `urls`, `objective` (BM25 passage focus), `section`, `max_chars`, `offset`, `format` (`auto`, `article`, `page`), `render`, `fresh` |
| `POST /v1/extract` (`web_extract`) | Extract exact CSS (`::text`, `::attr(name)`) or XPath fields and HTML tables via Scrapling, reusing cached HTML when present | `url`, `fields`, `tables`, `fresh` |

Diagnostic endpoints: `GET /health`, `GET /v1/stats`, `GET /v1/recent`.

## Architecture and security

- **Network jail.** The `app` container attaches only to `jail`, an internal Docker bridge with `inhibit_ipv4: true` and no default route. Its sole egress path is Stripe Smokescreen, which resolves DNS itself and refuses loopback, RFC 1918 private ranges, link-local metadata (`169.254.0.0/16`), CGNAT/Tailscale (`100.64.0.0/10`), and NAT64 on every request and redirect hop. SearXNG is the exception: it reaches the search engines directly, and only the app can call it.
- **Host and Origin checks.** The HTTP middleware rejects unrecognized `Host` headers (HTTP 421) and cross-origin browser requests (HTTP 403) to block DNS rebinding.
- **Credential guard.** Search queries matching common API keys, JWTs, or private key headers are rejected locally (`sensitive_query`) before leaving the host.
- **Deterministic routing.** No LLM runs inside the gateway. Every fallback, retry, cache hit, and extraction decision follows the fixed decision table in [`ROUTING.md`](ROUTING.md). Agent usage guidelines live in [`RESEARCH.md`](RESEARCH.md).
- **Optional browser rendering.** Off by default. For pages that build their content with JavaScript, set `COMPOSE_PROFILES=render` and `BROWSER_URL=http://chrome:9222` in `.env`, then run `docker compose up -d`. Headless Chromium runs in the same jail with a throwaway profile per page, no stealth patches and no simulated input. Pages that refuse the plain request are never sent to it, and every document Chrome wants next (a redirect, a script navigation, an iframe) is checked against robots.txt and the request's filters before it is requested. Upgrading from Crawl4AI: `CRAWL4AI_URL` no longer does anything. Replace it with the two settings above; until then the app logs a warning at startup and says so in `/health`.
- **Faster reads.** `RESPECT_ROBOTS=false` skips the robots.txt check. `DOMAIN_INTERVAL` (default 1 second between requests to one host) and `HOST_CONCURRENCY` (default 1) set how hard one site may be hit; loosening them speeds up several reads from the same site but makes rate limits more likely.
- **Optional archive fallback.** Off by default. With `ARCHIVE_FALLBACK=true`, a page that is gone, or whose host is down, comes back as the Internet Archive's latest copy, labelled with its capture date. This tells archive.org which dead URLs were read; URLs with a query string are never sent, and refused pages never use it.
- **Optional third-party Keenable backend.** Disabled by default (`KEENABLE_ENABLED=false`). Setting `KEENABLE_ENABLED=true` (keyless public endpoint or with `KEENABLE_API_KEY`) sends general search queries to `api.keenable.ai`; see [`ROUTING.md`](ROUTING.md) for `auto` routing, hedging, rescue, multi-hop follow-ups, and SearXNG fallback behavior.

## Testing and verification

Run the offline tests from the repository root with `uv` and Python 3.15. Set `CHROME_TEST=1` to include real Chrome tests (requires Docker). See the [validation report](VALIDATION.md) for dated results.

```sh
(cd app && uv run --frozen pytest -q tests)
(cd app && uv run --frozen pytest -q ../benchmarks/test_track3.py)
```

Live end-to-end validation against a running stack (42 cases covering search, reading, extraction, SSRF/redirect/DNS-rebinding defenses, failure handling, concurrency, and MCP):

```sh
python3 scripts/validate.py --base http://127.0.0.1:8890
```

Network jail verification (proves the `app` container cannot connect directly to the internet, private LAN ranges, CGNAT, metadata IPs, or the host Docker bridge):

```sh
bash scripts/check-jail.sh
```

SearXNG engine relevance probe (checks multi-term relevance rather than HTTP 200 status):

```sh
bash scripts/probe-searxng.sh
```

## Contributing and security

- Contribution workflow, coding constraints, and test commands: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- Private vulnerability reporting and security scope: [`SECURITY.md`](SECURITY.md)

## License and third-party notices

The gateway code in `app/` and scripts in this repository are licensed under the MIT License ([`LICENSE`](LICENSE)). Dependencies have their own licenses, including MPL-2.0 for `certifi`.

When deployed with `compose.yaml`, the stack runs upstream [`searxng/searxng`](https://github.com/searxng/searxng) as an unmodified Docker container under AGPL-3.0, plus [`stripe/smokescreen`](https://github.com/stripe/smokescreen) (MIT) and `alpine/socat` (GPL-2.0). Full third-party notices live in [`NOTICE`](NOTICE).
