# Routing

Routing is a fixed decision table in `app/retrieval/service.py` (with helper logic in `routing.py`, `multihop.py`, `excerpts.py`, `wiki.py`, `scholar.py`, and `keenable.py`). No LLM runs inside the gateway. Every response includes a `route` list showing which backend ran, why, how long it took, and what it returned.

The service makes **mechanical** decisions: timeouts, sizes, retries, extraction mode, excerpt budgets, and when to stop. It does **not** judge relevance. The calling agent judges relevance; a clean but off-topic result list is returned as is.

## Search (`web_search`)

| Situation | What happens | `outcome` |
|---|---|---|
| Query looks like it contains a credential (API key, token, private key) | Refused locally before leaving the host | `failed` (`sensitive_query`) |
| `backend: searxng` | SearXNG only | as below |
| `backend: ddgs` | DDGS news only, with the explicit configured backends. A general query with it is refused (HTTP 400) | as below |
| `auto`, general (default `KEENABLE_ENABLED=false`) | Self-hosted SearXNG metasearch, plus parallel Wikipedia MediaWiki and scholarly lanes when cues match | `ok`, `degraded` if engines failed and fewer than two answered, `empty` if none failed and 0 hits, `failed` (`search_failed`) if SearXNG errored or returned 0 hits while engines failed |
| `auto`, general with opt-in third-party Keenable (`KEENABLE_ENABLED=true`) | Keenable runs first (`auto` mode with hedge and rescue, see below; sends queries to `api.keenable.ai`). On error, rate limit, or empty degraded output, falls back automatically to SearXNG | As above, so a full self-hosted answer is `ok` and the route shows why Keenable was skipped. No hits without Keenable is `failed`, never `empty` |
| `auto`, news: SearXNG raises an error (down, timeout, bad response) or returns nothing while engines failed | **One** DDGS news attempt | `degraded` if DDGS returns results, `failed` otherwise |
| `auto`, news with a time range, and no result has a date | One DDGS news attempt; its dated results go first | `ok` |
| `auto`: SearXNG returns nothing and no engine failed | No fallback: nothing was found | `empty` |
| `auto`: results exist but are few | No fallback: a fixed count says nothing about relevance | `ok` |
| DDGS reported a rate limit in the last 5 min | DDGS is skipped; the route records the cooldown | `failed` (`rate_limited`) if nothing else answered |

**General SearXNG engines.** Default `SEARXNG_TEXT_ENGINES` is `"duckduckgo web,yandex,yahoo"` (`brave` remains enabled in `searxng/settings.yml` and can be added via `SEARXNG_TEXT_ENGINES`). DuckDuckGo Web and Yandex both receive ordinary queries. Yahoo, which allows one request every 2 s, joins as an optional third engine or fills a vacancy (a benched primary, or a `site:` query) only when it can start at once. DuckDuckGo Web and Yandex each start up to 16 requests immediately, then 2.5 a second. When the queue passes 2 s, each query uses one engine instead of two; past 30 s, a search fails and says so. `SEARCH_INTERVAL` scales all of these rates. Each engine is relevance-checked by canary and benched with backoff on refusals or repeated errors, with per-engine burst pacing. Queries pair ready engines from distinct upstream families (skipping `duckduckgo web` on `site:` queries), hedge to a remaining healthy engine if the initial pair returns empty or collapses to one engine, and merge results with Reciprocal Rank Fusion plus lexical query-term coverage, script/language alignment, and recency scoring (scoring against `objective` when supplied, otherwise `query`). Natural-language queries of 9 or more words also generate 1 to 2 distilled keyword backup queries on idle engines (disabled for operator queries like `site:` and code traces). Above 400 characters, natural-language questions use compact clause and whole-question searches instead of sending unsupported inputs; ranking and excerpts still use the full question.

**Parallel Wikipedia MediaWiki and scholarly lane.** On general queries (when `wikipedia_fast_path` is enabled and `excerpts: true`), the gateway queries the official Wikipedia MediaWiki API in parallel with web search (exact-title batching, prefix/Cirrus search, clean wikitext conversion, and a deterministic 2-hop infobox follower for indirect role questions), and batch-fetches any remaining Wikipedia URLs in a single API call. When a query carries clear scholarly signals (DOIs, arXiv/PubMed/PMC IDs, journal/proceedings/preprint/clinical cues), the gateway also queries OpenAlex, CrossRef, and NIH PubMed Central in parallel (`scholar.py`, $0 API cost, 850 ms budget) and merges high-coverage hits (title, authors, venue, year, decoded abstract, DOI/open-access URL).

**One named document (`site:<address of a page or file> words`).** With `excerpts: true`, the gateway reads that document itself, next to the search, for up to 5 s. If it matches the words it becomes result 1, marked `document: true`, whole when it fits in five times `excerpt_chars` (12,000 characters at most) and as a focused passage of that size when it doesn't. If the search finds only pages below the address, it is treated as a section and nothing changes.

**Multi-query fusion (`fuse: true`).** When multiple queries are supplied with `fuse: true`, all sub-queries run in parallel and merge into one deduplicated, ranked result set before excerpt fetching. Speculative page reads can optionally reserve per-branch slots (`FUSED_BRANCH_RESERVE=true`, off by default) via `BranchReserve` in `excerpts.py`. When some sub-queries fail, the outcome is `degraded` if the others returned results and `failed` if nothing came back; `failed_queries` lists each failed query with its error.

**Deterministic multi-hop follow-ups (`multihop.py`, requires `KEENABLE_ENABLED=true`).** When the optional Keenable backend is active and produces primary results for a multi-step question with a witnessed bridge entity or executable operand and a gap in local predicate coverage, `multihop.plan_followup` runs bounded local evidence planning (zero LLM, no recursion): it exposes hidden Wikipedia passages, fetches follow-up Wikipedia titles, or issues a targeted follow-up search and merges the new evidence back into the ranked results. It does not run in the default `KEENABLE_ENABLED=false` self-hosted configuration.

**Query-focused excerpt budgeting and qualification preservation (`excerpts.py`).** When `excerpts: true`, the gateway streams engine batches to start fetching top diverse pages before slower engines finish, focuses passages with coverage-aware submodular BM25, and applies per-rank character budgets (`cap_service`). Passages containing structural qualifications (`Note:`, `Exception:`, `Scope:`, `Correction:`, `Warning:`, `Errata:`, footnotes `†`/`‡`/`[^`, code fences, Markdown tables, PDF `[page N]` or CSV row markers) are treated as atomic so budgets never cut off a caveat or table mid-block.

**Site echo-spam filtering and wrapped-URL domain exclusions.** Low-value pages whose title or URL merely echoes the raw query string (`is_query_echo_spam`) are dropped before ranking and follow-up planning. Optional `exclude_domains` filters matching hosts and subdomains before `max_results` slicing and excerpt fetching, first unwrapping up to 3 hops of proxy/archive URLs (`r.jina.ai`, `wsrv.nl`, `web.archive.org`, and `url`/`u`/`q`/`target` redirect parameters) so exclusions cannot be bypassed through URL proxies.

**Optional third-party Keenable backend (`KEENABLE_ENABLED=true`).** Disabled by default (`KEENABLE_ENABLED=false`) so the stack runs 100% self-hosted at $0 API fees without sending queries to external search APIs. When opted in via `KEENABLE_ENABLED=true`, general search queries are sent to Keenable's third-party API (`api.keenable.ai`, either keyless public endpoint or keyed with `KEENABLE_API_KEY`). `KEENABLE_MODE=auto` routes direct natural-language questions to `realtime` first and sends keyword/operator/code/scholarly/forced-multihop queries straight to `pro` (`routing.py`). With `KEENABLE_HEDGE_ENABLED=true`, slow keyed `pro` calls race against `realtime`; with `KEENABLE_RESCUE_ENABLED=true`, weak `realtime` evidence triggers at most one `pro` escalation or unquoted semantic rescue. Rate limits (`429` / `X-RateLimit-Remaining`) put that pool in a cooldown until its reset. Searches use the other Keenable pool if it is allowed, and otherwise fall back automatically to SearXNG. Requests set `disable_cards`, so the pages Keenable writes itself with AI are left out and ordinary web pages take their place.

**Keenable has two pools**, each with its own pacing, quota and cooldown: the key (100,000 free requests a month) and the keyless public pool of the server's IP address (an hourly limit, plus a 30-day budget Keenable doesn't publish).

| Setting | Which pool a search uses |
|---|---|
| Key only | The key. |
| `KEENABLE_PUBLIC_FALLBACK=true` | The key. The public pool when the key is out of credits (HTTP 402, one search tries it again each hour) or refused. |
| `KEENABLE_PUBLIC_FIRST=true` | The public pool. The key when the public pool is refused, or when a burst would queue more than 0.15 s longer there (1 s once fewer than 20,000 credits are left). |

- Both pools allow 10 requests a second. The gateway starts at most 8 in any 1.15 s on the public pool (9 in 1.1 s on the key), so a full 8-query call goes out at once and only what follows it waits.
- A search that gets no reply within 3 s is sent once more. Replies normally take about 0.4 s.
- Hedges, rescues, escalations and `realtime` searches always need the key.
- When only the public pool is left and it falls below 400 requests per remaining hour, each tool call sends its first 2 queries to Keenable and the rest to SearXNG, and follow-up searches stop. One large batch then can't use up the hour for everyone.
- Raw Keenable replies are cached for 15 min by upstream request, so asking again with another `max_results`, `objective` or excerpt size costs nothing. `fresh: true` skips this cache too.
- `/v1/stats` reports `by_pool`, `credits_remaining` and `quota_remaining`; `/health` adds a note below 20,000 credits.

**DDGS is news only.** Its text backends are disabled because they frequently return empty or single-word results from server IPs. Its news backends (`duckduckgo`, `bing`) return dated stories when SearXNG news fails, returns undated items, or returns fewer than 4 results. The DDGS attempt never retries an engine SearXNG just saw refuse us. DDGS runs one search at a time.

**Merging:** results are deduplicated on a canonical URL. The canonical form lowercases the host and drops the fragment, a default port, and tracking parameters (`utm_*` and similar). The first source wins.

**Each result** carries:
- `source` (the domain)
- `publisher` when a news engine names it
- `published_at` when the engine gives a date, otherwise null
- `backend` and `engines`

These are search snippets, not evidence; read the page (or pass `excerpts: true`).

**Caching:** `ok` and `empty` general searches are cached for 15 min (`search_ttl = 900`), news for 5 min (`news_ttl = 300`), and `degraded` results for 60 s (`degraded_ttl = 60`). An answer from the free engines while Keenable is unavailable is kept only until Keenable is due back (at least 60 s). Failed searches are never cached. The key normalizes query case/whitespace and shares across `max_results`. `fresh: true` skips the cache.

## Read (`web_read`)

These rules apply to each URL. A batch never fails because one URL did.

| # | Situation | What happens | `outcome` / `error.kind` |
|---|---|---|---|
| 1 | URL is not a public http(s) URL: carries credentials, non-http scheme, literal private/loopback/CGNAT IP, `localhost`, `.internal`, `.local`, or `.ts.net` | Rejected before any network use | `invalid_url` |
| 2 | `render: always` and rendering is off | Refused | `render_unavailable` |
| 3 | stackoverflow.com and other StackExchange sites | StackExchange API 2.3 (question plus answers by votes, as Markdown) | `ok`. Falls through to a plain fetch if the API fails |
| 3a | GitHub `/tree/<ref>/<dir>`, `/issues` and `/pulls` without a query; PubMed Central articles; PubMed records | GitHub REST API; NCBI E-utilities | Same |
| 3b | YouTube watch page | Title, channel, date and description from the page. Captions are disallowed by robots.txt, so there is no transcript | `ok` with a warning |
| 4 | `github.com/<owner>/<repo>/blob/<ref>/<path>`, or public Google Docs / Slides / Sheets / Drive share URLs | Rewritten to raw file or public HTML/download export | |
| 4a | dblp search API or record export on `dblp.org` | Rewritten to `api.dblp.org`, dblp's server for programs | |
| 5 | `robots.txt` disallows us (token `web-retrieval`) | Not fetched | `robots_disallowed` |
| 5a | arXiv `/api/query`, Zenodo `/api/records`, dblp's API, PyPI `/pypi/<name>/json` | Exempt from row 5: these APIs are published for programs. Called under our own name, one request at a time, at least 3 / 2 / 1 / 1 s apart | |
| 6 | Fetch goes through Smokescreen. Sends `Accept: text/markdown` first, no cookies, follows at most 8 redirects, checks every hop | | |
| 6a | Destination resolves to a non-public address (directly, after a redirect, or after DNS rebinding) | Refused by Smokescreen | `blocked` |
| 6b | Server omits its intermediate certificate | Fetched from the address in the certificate, verified for this host against the public roots, then retried. Any other certificate error stays an error | `ok` / `tls` |
| 6b2 | DNS failure, timeout, or site unreachable | Not retried if it timed out. Other failures get at most one retry | `dns` / `timeout` / `unreachable` |
| 6b3 | The whole download, redirects included, takes over 20 s (`FETCH_TIMEOUT`) | Stopped, unless data is still arriving: then up to 60 s (`SLOW_FETCH_TIMEOUT`) | `timeout` |
| 6c | 429, or 5xx with `Retry-After` <= 15 s | One retry after the wait | |
| 6d | 429 with a longer wait, or still 429 | Wait is returned to the caller; we do not sleep it | `rate_limited`, `retry_after_s` |
| 6e | 404 / 410 | Cached for 5 min (`error_ttl = 300`) | `not_found` |
| 6f | 401 / 403 / challenge page (Cloudflare, Akamai, captcha) | Never rendered. If the URL holds a DOI, the DOI registry's record (authors, journal, abstract) comes back instead, marked **`incomplete`** | `needs_browser` / `access_denied` |
| 6f2 | Page gone or host down (6b2, 6e, 5xx), `ARCHIVE_FALLBACK=true`, and no query string in the URL | Internet Archive's latest copy, with `archived_at` and a warning | `ok` |
| 6g | Body larger than 15 MB (64 MB for PDFs) | Stopped mid-download | `too_large` |
| 6h | More than 128 fetches waiting (`max_pending = 128`) | Fails fast | `busy` |
| 7 | Body starts with `%PDF-` (whatever the header says) | pdfium text, with `[page N]` markers, in a child process capped at 512 MB and 10 s (30 s for large files) | `ok`. **`incomplete`** with the pages read so far if it hits a cap, `timeout` / `too_large` if there are none |
| 7a | PDF with no text layer (scanned), direct reads only | Local OCR (English) of the first 20 pages, at most 45 s | `ok` with a warning if every page was read, else **`incomplete`** |
| 7b | DOCX, XLSX, PPTX, EPUB, Jupyter notebooks | Converted to Markdown in the same kind of child process | `ok` |
| 8 | Labelled PDF, but bytes are not a PDF | | `malformed_content` |
| 9 | Markdown, JSON, CSV/TSV, plain text, or untyped body that decodes as text | Kept as structured text (JSON pretty-printed; CSV/TSV rows preserved intact) | `ok` |
| 10 | Images, other archives, other binaries | | `unsupported_content` |
| 11 | HTML | Article-vs-page choice below | `ok` |
| 11a | The browser is sent on to an address that robots.txt or the request's filters refuse | Stopped before Chrome requests it | `robots_disallowed` / `blocked` |
| 12 | HTML with under 200 chars of text plus marks of a JavaScript app (empty app mount, `<noscript>` plea, heavy inline script, or many script tags) | Rendered if rendering is on, otherwise flagged | **`incomplete`** + browser hint |
| 13 | HTML with under 200 chars of text and no such marks (short FAQ, example.com) | Short counts as complete | `ok` |

**Choosing article or page.** Both are made from the same bytes, with no refetch and no browser:

- **article:** Trafilatura's main-content extraction. Keeps links, tables, and formatting.
- **page:** the whole main region converted to Markdown, after removing nav, header, footer, aside, forms, scripts, and heading permalinks.

The **page** wins if any of these hold, checked in order. The first that applies is the `route` reason:

1. The article kept less than 30% of the page's text (repo pages, landing pages).
2. 30% or more of the page's text is link text, so it is a list or hub page (HN, BBC section fronts, release lists, blog indexes). Trafilatura would drop the list as boilerplate.
3. The page has at least 3 code blocks, table rows, or prices, and the article lost more than a tenth of them.

Otherwise the **article** wins. Both versions are cached, so `format: article` or `format: page` can override the choice later without fetching again.

**Shaping the output** (applied in this order):
1. `section`: only the part under the first heading that contains this text.
2. `objective`: the passages that best match it, keeping complete CSV rows, footnotes, tables, and release/vintage sections intact.
3. `offset` / `max_chars`: a window. `next_offset` continues it.

`content_sha256` hashes the whole text, so every chunk of one snapshot has the same hash. If the hash changes, the page changed between reads.

**Caching:**

| Response | Kept for |
|---|---|
| Normal (`page_ttl`) | 15 min (`900 s`) |
| `private`, `404`/`410`, or `incomplete` (`error_ttl`) | 5 min (`300 s`) |
| `no-store` | never |
| Transient failures (timeouts, 5xx, 429, network) | never |

## Extract (`web_extract`)

| Situation | What happens |
|---|---|
| A cached copy of the page's HTML exists (from a read in the last 15 min) | Scrapling runs on it: no refetch |
| Otherwise | One HTTP fetch, with the same rules as a read, then Scrapling |
| A field selector matches nothing | Field comes back empty, with a warning. Never guessed |
| Nothing matched and rendering is on | Page is rendered once and selectors are tried again |
| `tables: true` | Every `<table>` comes back as rows of cells |

Adaptive selector relocation is off.

## Limits that apply to everything

**Concurrency:**
- 24 concurrent searches (`search_concurrency = 24`; per-engine locks and pacing enforce upstream spacing)
- 1 DDGS search at a time
- 24 concurrent fetches (`fetch_concurrency = 24`)
- 128 maximum queued fetches (`max_pending = 128`, excess fails fast with `busy`)
- 1 request per host at a time (`host_concurrency = 1`), at least 1 s apart (`domain_interval = 1.0`; shared HTTP/2 multiplexing for Wikipedia API, scholarly APIs, and `robots.txt`)

**Retries:** at most one, and never on a timeout (except a Keenable search, see its section).

**Identical requests:** concurrent identical searches and reads share one upstream call, for every caller.

All values live in `app/retrieval/config.py`, and each can be overridden with an environment variable of the same name (upper case).
