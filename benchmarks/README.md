# Benchmarks

The gateway ran without a paid search API, an internal LLM or a headless browser. Track 3 uses an external reader and grader, which can incur API charges. The saved results cover different revisions and dates.

## Upstream benchmark repositories

| Track | Repository | Pinned commit | What it measures |
|---|---|---|---|
| Track 1 | `https://github.com/scrapinghub/article-extraction-benchmark` | `4a3bc979f76c0df73cb95fe272e2fc1b96f9f010` | Offline HTML main-text extraction on 181 articles |
| Track 2 | `https://github.com/WebCrawlerAPI/scraping-benchmark` | `944293a88f4ce5350a19be3287cd88447a48800f` | Live web scraping to Markdown on 867 valid URLs |
| Track 3 | `https://github.com/cloro-dev/web-search-api-benchmark` | `8d4d62a8c45c48c87170882c45f7d87e94b0fc5d` | End-to-end Search QA on SimpleQA Verified (1,000), FreshQA (358), and FRAMES (824) |

## Track 1: article extraction (Scrapinghub, 181/181 pages)

[Saved summary](results/track1_scrapinghub_181.json), Dec 21, 2026. Scrapinghub's `articleBody` references are plain text, so the main comparison removes link destinations from Markdown. The second row keeps them. ± gives the bootstrap standard deviation from 200 resamples.

| Scoring mode | F1 | Precision | Recall |
|---|---:|---:|---:|
| Plain text (links unwrapped) | **0.9715 ± 0.0036** | 0.9611 | 0.9821 |
| Raw Markdown (links intact) | 0.9178 ± 0.0063 | 0.8745 | 0.9656 |

- **Rank:** #1/35 by plain-text F1 (34 upstream outputs plus one gateway entry), #2/14 by recall among entries with F1 ≥ 0.90. Only `rs_trafilatura` had higher recall in that group (0.9897).
- **Comparisons:** Fresh Trafilatura 2.3.1 scored 0.9525 with defaults and 0.9598 with `include_comments=False`. Paired 95% bootstrap intervals for the gateway's F1 advantage excluded zero in both cases. The gaps to archived AutoExtract (0.9700) and `rs_trafilatura` (0.9700) were inconclusive: intervals [−0.0100, +0.0140] and [−0.0057, +0.0089] respectively (5,000 paired page resamples, seed 20261221).
- **Timing:** `run_track1.py` took 1.419 s (7.84 ms/page) including file reads, decompression and link processing but excluding scoring. It selected `trafilatura` 180 times and `page-markdown` once. Extraction alone on preloaded HTML reached **156.7 pages/s** (6.38 ms/page, Ryzen 9 9950X, pinned to CPU 8, median of five identical-output passes after one warmup).

Reproduce:

```sh
git clone https://github.com/scrapinghub/article-extraction-benchmark.git benchmarks/repos/article-extraction-benchmark
git -C benchmarks/repos/article-extraction-benchmark checkout 4a3bc979f76c0df73cb95fe272e2fc1b96f9f010
cd app && uv run --frozen python ../benchmarks/run_track1.py \
  --dataset-dir ../benchmarks/repos/article-extraction-benchmark \
  --out ../benchmarks/results/track1_scrapinghub_181.json
```

### Blind extraction checks (Dec 21, 2026)

The extraction changes were frozen before scoring these public test sets; rerunning after review fixes reproduced identical scores. Baseline scores below use `1367677`.

- **[WebMainBench](https://github.com/opendatalab/WebMainBench/tree/996a4feed920f557e2c0f6bf93bce96a74b1dcf1)** ([545 calibrated pages](https://huggingface.co/datasets/opendatalab/WebMainBench/tree/5da0972e9b58d0c7891ae75053ced97c268f52e3), Apache-2.0). Overall Markdown score rose from 0.3881 to **0.4513**, versus 0.4089 for whole-page `html-to-markdown` 3.18.1 and 0.3749 for Trafilatura 2.3.1 in Markdown mode. Code stayed at 0.5095 versus Trafilatura's 0.3264. Table edit rose from 0.1522 to **0.2580** and table TEDS from 0.3158 to **0.5181**. The upstream scorer averages five metric means without an LLM. It skips ineligible pairs, so table counts changed from 101 to 111 rather than comparing the same 101 tables.
- **[WCXB](https://github.com/Murrough-Foley/web-content-extraction-benchmark/tree/c039d5ee9f5a3a984a0e167e63aacd04e76e78a9)** (Murrough Foley, CC BY 4.0). We used the development split for tuning and excluded 139 test pages with identical HTML hashes in development for the test-exclusive score. Mean plain-text word F1 rose from 0.8597 to **0.8711** on the remaining 372 pages and from 0.8416 to **0.8599** on all 511. Trafilatura 2.3.1 with comments disabled scored slightly higher (0.8714 and 0.8632).

## Track 2: live scraping to Markdown (WebCrawlerAPI, 867 valid URLs)

Saved raw JSONLs (measured at commit `61cfccd`, Dec 10, 2026, before `v0.2.0`): [`results/track2_full_robots_off.jsonl`](results/track2_full_robots_off.jsonl) and [`results/track2_full_robots_on.jsonl`](results/track2_full_robots_on.jsonl).

The default robots-on run ranked **#1/8 on F1 among each scraper's successful reads** (0.6282) but **#6/8 when failures scored zero** (0.4550). The gateway returned fewer pages than any comparator. These are different sets of successes, so the conditional rank does not show who extracts the same pages best.

A Dec 21 rerun at `1367677`, before the new extraction changes, returned 625/867 pages with robots on. Its OK-only and all-URL F1 were 0.6263 (#1/8) and 0.4515 (#6/8). On the 614 pages that both it and WebCrawlerAPI returned, its mean F1 was 0.0144 lower (paired 95% bootstrap interval −0.0327 to +0.0040).

**Denominators:** The table uses all 867 valid URLs in `dataset-1-0-0.csv`. The upstream exporter drops 61 URLs with an archived HTTP 404 in any run. On that 806-URL subset, the Dec 21 run returned 621/806 and scored 0.6262 on successes and 0.4825 overall. Competitor rows use archived September/October results, with Context.dev's main-content-only variant and Firecrawl's default. Each gateway setting ranks separately against seven comparators.

### Extraction quality and size (Dec 10 gateway runs)

| Scraper | OK / 867 | F1 (OK) | F1 (all 867) | Coverage (OK) | Recall (OK) | Precision proxy (OK) | No-lie rate (OK) | Median chars (OK) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ax0s-web-retrieval (robots off) | 651 | 0.6290 | 0.4723 | 94.3% | 71.2% | 70.1% | 99.1% | 3,020 |
| **ax0s-web-retrieval (robots on)** | 628 | **0.6282** | **0.4550** | 94.1% | 71.3% | 70.0% | 99.0% | 3,060 |
| WebCrawlerAPI (headless Chrome) | 770 | 0.6218 | 0.5522 | 92.6% | 72.6% | 70.1% | 99.1% | 3,956 |
| Context.dev | 786 | 0.5669 | 0.5140 | 92.6% | 78.8% | 60.2% | 98.0% | 5,983 |
| Crawl4AI | 775 | 0.5605 | 0.5010 | 92.3% | 75.7% | 60.5% | 98.2% | 4,954 |
| Spider | 770 | 0.5202 | 0.4620 | 88.7% | 73.0% | 60.6% | 98.8% | 6,203 |
| Firecrawl | 839 | 0.5150 | 0.4984 | 89.0% | 74.9% | 58.4% | 98.5% | 7,821 |
| Crawlbase | 768 | 0.4646 | 0.4115 | 74.9% | 46.6% | 83.1% | 99.7% | 713 |
| Jina | 835 | 0.1783 | 0.1717 | 87.4% | 73.5% | 28.3% | 96.4% | 16,399 |

F1 averages per-page scores. The precision proxy is one minus the fraction of noise tokens found. The `no-lie` rate measures how often the full noise phrase was absent. Neither measures factual accuracy. Character medians use the midpoint for even counts and round to the nearest whole character.

### Latency breakdown (all 867 URLs vs OK pages only)

Because failed fetches can either return quickly (robots disallow, DNS error, 403) or hit the fetch timeout, all-867 and OK-only latency distributions are reported separately.

| Run | Scope | p50 | Mean | p95 | p99 |
|---|---|---|---|---|---|
| ax0s-web-retrieval (robots off) | All 867 URLs | 467 ms | 912 ms | 2.47 s | 9.58 s |
| ax0s-web-retrieval (robots off) | OK pages only (651) | 501 ms | 816 ms | 2.40 s | 5.07 s |
| ax0s-web-retrieval (robots on) | All 867 URLs | 727 ms | 1.11 s | 3.13 s | 6.39 s |
| ax0s-web-retrieval (robots on) | OK pages only (628) | 770 ms | 1.15 s | 3.11 s | 6.89 s |

Upstream competitor latencies on the same 867 URLs (p50 all-867 / p95 OK / p99 OK): Crawl4AI (`1,604 ms` / `22.7 s` / `49.5 s`), Firecrawl (`3,548 ms` / `14.8 s` / `26.3 s`), Context.dev (`3,561 ms` / `13.6 s` / `39.7 s`), Jina (`5,388 ms` / `17.1 s` / `28.1 s`), Spider (`5,755 ms` / `47.0 s` / `103.5 s`), WebCrawlerAPI (`8,295 ms` / `34.1 s` / `57.1 s`), and Crawlbase (`9,841 ms` / `67.5 s` / `132.7 s`).

Paired head-to-head on exact shared OK URLs (`robots off`), `ax0s-web-retrieval` beats 6 of 7 competitors on F1: Jina (`+0.4439`, 548W/53L), Crawlbase (`+0.1050`, 354W/146L), Spider (`+0.0757`, 325W/238L), Firecrawl (`+0.0682`, 330W/233L), Crawl4AI (`+0.0524`, 330W/220L), and Context.dev (`+0.0446`, 283W/264L). On the 637 URLs both it and WebCrawlerAPI succeed on, headless-Chrome WebCrawlerAPI edges F1 by `+0.0170` while running `16.6x` slower on OK p50 (`8,311 ms` vs `501 ms`) and `14.2x` slower on OK p95 (`34.1 s` vs `2.40 s`).

Reproduce:

```sh
git clone https://github.com/WebCrawlerAPI/scraping-benchmark.git benchmarks/repos/scraping-benchmark
git -C benchmarks/repos/scraping-benchmark checkout 944293a88f4ce5350a19be3287cd88447a48800f
cd app && uv run --frozen python ../benchmarks/run_track2.py \
  --dataset-dir ../benchmarks/repos/scraping-benchmark \
  --out ../benchmarks/results/track2_fresh.jsonl
```

Add `--no-robots` to reproduce the `robots_off` run.

## Track 3: Search QA (cloro-dev benchmark, self-hosted SearXNG-only)

Saved raw JSONL (measured at commit `61cfccd`, Dec 10, 2026, before `v0.2.0`): [`results/track3_full_2182.jsonl`](results/track3_full_2182.jsonl) (2,182/2,182 questions, 0 benchmark-mirror leaks remaining, 1 failed search row on FRAMES `#496`).

Benchmark rules and methodological limits:

1. Exclude `huggingface.co` and `kaggle.com` before excerpt fetching (`exclude_domains: ["huggingface.co", "kaggle.com"]`). Public search engines frequently return dataset mirrors for benchmark questions (especially FRAMES), which inflates scores if left in.
2. Run the exact upstream `claude-haiku-5-5` reader, grader, and `SUPPORT_PROMPT` (`--support-check`) from `cloro-dev/web-search-api-benchmark` (`runs/haiku-2026-11/report.md`), using the same `--as-of` dates (`2026-11-05` for FreshQA, `2026-11-10` for FRAMES).
3. **Different dates:** The comparison uses November 2026 Haiku rereads and regrades of archived competitor results versus the Dec 10 gateway run. Support scores use the single-request SerpApi run and the `nodata` variants for Keenable and Perplexity. Live content changes, especially for FreshQA. These scores do not measure the current gateway or the stricter runner below.
4. **Single-hop retrieval:** The archived gateway answered only 20.8% of multi-hop FRAMES questions correctly with support. That result includes the failed search.

### Full dataset (2,182/2,182 questions: 1,000 SimpleQA Verified, 358 FreshQA, 824 FRAMES)

Correct and supported (`--support-check`) with 95% Wilson confidence intervals, compared against all 10 published APIs in `runs/haiku-2026-11/report.md`:

| Search API | SimpleQA Verified (1,000) | FreshQA (358) | FRAMES (824) | Combined (2,182) |
|---|---|---|---|---|
| Cloro | 94.1% (92.5 to 95.4) | 79.9% (75.4 to 83.7) | 73.7% (70.6 to 76.6) | 84.1% (82.5 to 85.5) |
| Exa | 94.9% (93.4 to 96.1) | 81.8% (77.5 to 85.5) | 47.5% (44.1 to 50.9) | 74.8% (73.0 to 76.6) |
| Perplexity\* | 95.5% (94.0 to 96.6) | 79.1% (74.5 to 82.9) | 41.5% (38.2 to 44.9) | 72.4% (70.5 to 74.2) |
| Parallel | 94.7% (93.1 to 95.9) | 77.7% (73.1 to 81.7) | 41.4% (38.1 to 44.8) | 71.8% (69.8 to 73.6) |
| Keenable\* | 95.0% (93.5 to 96.2) | 74.3% (69.5 to 78.6) | 30.8% (27.8 to 34.1) | 67.4% (65.4 to 69.3) |
| Brave | 89.5% (87.4 to 91.3) | 79.6% (75.1 to 83.5) | 24.6% (21.8 to 27.7) | 63.4% (61.3 to 65.4) |
| **ax0s-web-retrieval\* (self-hosted)** | **90.9% (89.0 to 92.5)** | **81.8% (77.5 to 85.5)** | **20.8% (18.1 to 23.7)** | **62.9% (60.9 to 64.9)** |
| You.com | 88.3% (86.2 to 90.1) | 78.5% (73.9 to 82.4) | 21.6% (18.9 to 24.5) | 61.5% (59.4 to 63.5) |
| Tavily | 88.2% (86.1 to 90.1) | 71.2% (66.3 to 75.7) | 16.5% (14.1 to 19.2) | 58.3% (56.3 to 60.4) |
| Firecrawl | 87.9% (85.7 to 89.8) | 67.0% (62.0 to 71.7) | 14.9% (12.7 to 17.5) | 56.9% (54.8 to 59.0) |
| SerpApi (single) | 38.3% (35.3 to 41.4) | 54.7% (49.6 to 59.8) | 7.3% (5.7 to 9.3) | 29.3% (27.4 to 31.2) |

\* `huggingface.co` and `kaggle.com` excluded.

**Two denominators:** On all questions, 1,373/2,182 answers were correct and supported (**62.9%, #7/11**). Among the 1,416 graded correct, 1,373 had support (**96.96%, #5/11**). Conditional support ranked #1/11 on SimpleQA Verified (909/909, 100.0%) and FreshQA (293/312, 93.9%), but #11/11 on FRAMES (171/195, 87.7%). The support check asks whether the retrieved text backs the answer, not whether every clue has a citation.

### Calibration, grounding, and FreshQA false-premise breakdown (all 11 APIs)

Computed directly from `results/track3_full_2182.jsonl` and `runs/haiku-2026-11/*/*.jsonl`:

| Search API | Combined Wrong % | Precision when attempted (`Acc \| Att`, 2,182) | FRAMES `Acc \| Att` | SimpleQA Grounding (`Sup / Cor`) | FreshQA Grounding (`Sup / Cor`) | FreshQA False-Premise (118 Qs) |
|---|---|---|---|---|---|---|
| **ax0s-web-retrieval\* (self-hosted)** | **4.9%** | **93.0%** (#1) | **84.4%** (#1) | **100.0%** (0 rej, #1) | **93.9%** (19 rej, #1) | **74.6%** (88/118, #1) |
| Exa | 6.8% | 91.8% | 82.9% | 99.9% (1 rej) | 91.8% (26 rej) | 71.2% (84/118) |
| Brave | 5.9% | 91.7% | 78.6% | 99.8% (2 rej) | 91.3% (27 rej) | 66.1% (78/118) |
| You.com | 5.2% | 92.5% | 79.2% | 99.7% (3 rej) | 90.9% (28 rej) | 66.1% (78/118) |
| Cloro | 9.2% | 90.6% | 82.0% | 97.5% (24 rej) | 89.1% (35 rej) | 65.3% (77/118) |
| Parallel | 6.9% | 91.4% | 84.1% | 99.7% (3 rej) | 92.4% (23 rej) | 64.4% (76/118) |
| Perplexity\* | 7.4% | 90.9% | 80.5% | 99.8% (2 rej) | 91.3% (27 rej) | 64.4% (76/118) |
| Keenable\* | 6.6% | 91.4% | 79.4% | 99.6% (4 rej) | 88.1% (36 rej) | 50.8% (60/118) |
| Tavily | 4.9% | 92.5% | 77.2% | 99.2% (7 rej) | 87.6% (36 rej) | 50.8% (60/118) |
| Firecrawl | 5.6% | 91.4% | 74.7% | 99.2% (7 rej) | 83.3% (48 rej) | 48.3% (57/118) |
| SerpApi (single) | 4.6% | 87.4% | 76.5% | 98.5% (6 rej) | 79.4% (51 rej) | 29.7% (35/118) |

FreshQA false-premise split: `ax0s-web-retrieval` ranks **#1 of 11** on both `never-changing false-premise` (**74.6%**, 47/63) and `slow-changing false-premise` (**74.5%**, 41/55), and **#3** on `slow-changing` true-premise (**76.5%**, behind Cloro and Exa at 78.3%). On SimpleQA topics, it ranks **tied #1** on TV shows (95.0%) and **#2** on Geography (93.7%).

Paired exact McNemar significance (`--support-check`): `ax0s-web-retrieval` posts statistically significant wins across all three datasets over Firecrawl (`p < 0.01`), Tavily (`p < 0.03`), and SerpApi (`p < 10^-19`); beats You.com on SimpleQA (`p = 0.032`); and beats Keenable on FreshQA (`p = 0.0013`).

**Rerun on Dec 22, 2026** (commit `b98febb`, self-hosted, same 2,182 questions): 63.6% correct and supported overall, 92.1% on SimpleQA, 83.2% on FreshQA and 20.4% on FRAMES, with 93.8% precision when it answered. Every difference from the table above is small. Scores are in `results/track3_b98febb.jsonl`.

### Search latency (self-hosted Track 3)

From `results/track3_full_2182.jsonl`:

| Dataset | Queries | p50 | p95 | p99 |
|---|---|---|---|---|
| SimpleQA Verified | 1,000 | 1.65 s | 2.71 s | 3.36 s |
| FreshQA | 358 | 1.42 s | 2.10 s | 2.73 s |
| FRAMES | 824 | 1.62 s | 2.61 s | 3.12 s |
| Combined | 2,182 | 1.60 s | 2.62 s | 3.17 s |

On the 1,000 SimpleQA queries (compared against `runs/simpleqa-2026-11/results/*.jsonl`), `2.71 s` p95 ranks **#4 of 11**, faster than Exa (`2.86 s`), Firecrawl (`3.16 s`), Tavily (`3.47 s`), Parallel (`4.08 s`), SerpApi (`35.5 s`), and Cloro (`76.6 s`), and `3.36 s` p99 ranks **#3 of 11** behind Perplexity (`0.67 s`) and Brave (`1.66 s`), tighter than You.com (`3.84 s`), Exa (`4.35 s`), Parallel (`4.43 s`), Firecrawl (`4.92 s`), and Tavily (`5.01 s`).

Start a fresh run against a local `docker compose up -d` stack (default `KEENABLE_ENABLED=false`). The historical JSONL is not a compatible checkpoint:

```sh
git clone https://github.com/cloro-dev/web-search-api-benchmark.git benchmarks/repos/web-search-api-benchmark
git -C benchmarks/repos/web-search-api-benchmark checkout 8d4d62a8c45c48c87170882c45f7d87e94b0fc5d
python3 benchmarks/run_track3.py \
  --dataset-dir benchmarks/repos/web-search-api-benchmark \
  --base http://127.0.0.1:8890 \
  --llm anthropic \
  --out benchmarks/results/track3_fresh.jsonl
```

Search failures and invalid grades go to `track3_fresh.errors.jsonl` and stop the final report. To retry them, repeat the same command with `--resume` on the **scored** file, not the error sidecar. The runner checks the configuration, question IDs and completed grades before skipping any rows.

Set `ANTHROPIC_API_KEY` when using `--llm anthropic` (or pass `--llm claude` to call the Claude CLI).

## End to end: searching and reading together

`run_e2e.py` gives an agent `web_search` and `web_fetch` and compares arms on the same questions. Use it to choose between gateway versions, readers, tool shapes, formats and prompts. The Agent track below only searches, and its published rows make it the one to use against other APIs.

```sh
cd app
uv run --frozen python ../benchmarks/run_e2e.py run --out /private/path/run1 --arms arms.json --n 100 \
  --stats-url http://127.0.0.1:8890
uv run --frozen python ../benchmarks/run_e2e.py report /private/path/run1
```

`arms.json` names the arms. Differences are reported against the first:

```json
{"main":   {"url": "http://127.0.0.1:8901"},
 "branch": {"url": "http://127.0.0.1:8902"},
 "closed": {"closed_book": true}}
```

| Setting | Values |
|---|---|
| `url` | the gateway for searches and reads |
| `reader` | `gateway` (default): `/v1/read`, with an optional objective and offset. `fixed`: the plain httpx and Trafilatura helper of our earlier runs |
| `search` | `single` (default): one query. `multi`: a required objective and 1 to 3 short queries |
| `format` | `text` (default) or `json`: what the agent is shown |
| `search_body`, `read_body` | extra request fields. The default search is Pi's: 8 results, snippets only. The Dec 23 comparisons below used `{"max_results": 10, "excerpts": true, "excerpt_chars": 1600}` |
| `system` | another system prompt; `{budget}` is filled in |
| `hook` | `file.py:function`, called with (request body, response) and returning the response, to try a ranking |
| `closed_book` | no tools |
| `calls_from` | in a replay, the recorded arm whose tool calls to use |

**Questions.** `--questions deepsearchqa browsecomp omniscience` (the default) reads `DSQA-full.csv`, `browse_comp_test_set.csv` and `AA-Omniscience-v1.1.csv` from `--data-dir`. Any path to a JSONL file works too, with `id`, `problem` and `answer`: a string for one answer, a list for a set. `type` can be `single`, `set` or `list`, and the order of a list is not graded. `--ids FILE` limits the run to those ids.

**A run.**

- The arms of a question run back to back in random order. If two arms send the same request for a question, they share the response.
- An answer gets 20 tool calls (`--budget`). Then the tools are removed and the agent must answer. A timeout or a crash scores 0. An outage or usage limit at the model provider stops the run instead.
- Agents may read any public address. The leak filter drops results and pages from dataset hosts, those that name a benchmark, and those with 15 consecutive question words.
- The same command resumes an interrupted run, and refuses if a model, setting, gateway version or this code changed. `--n` and `--repeats` can grow.
- The run folder holds the exact models, every raw response and what each agent saw. It also holds questions and answers, so keep it private.

**Models.** Haiku 5.5 at medium effort answers and Sonnet 5.6 at low effort grades, through Pi's subscription logins. `--model` and `--judge` take others as `provider/model:thinking`. Scores from different answering models can't be compared.

**Scores.** One answer scores 1 if it is right and nothing else is offered. Sets score F1. The grader sees only the question, the reference and the final answer. Of 48 answers from the Dec 23 runs, it scored 44 within 0.05 of the saved GPT-6.1 Terra grades. One of the other four is a deliberate difference: a right single answer next to a wrong one scores 0 here and 0.67 there.

**Why an answer was imperfect.** Each gets one label, and the report says how it was settled.

| Label | Meaning | Settled by |
|---|---|---|
| `run_failed` | no final answer | rule |
| `no_search` | the agent used no tool | rule |
| `shown_missed` | everything missing was on screen | text, if a missing item's own words were shown (a mention, not proof of evidence); otherwise a model that has to quote the passage, and the quote is checked |
| `never_shown` | something missing was not on screen | model |
| `tool_error` | the same, and a search failed or no page could be read | rule, after the model |
| `extra_wrong` | nothing missing, but wrong items added | rule |

**Replay.** `--replay RUN` sends nothing to a gateway. It keeps the recorded tool calls, applies the arm's hook, leak filter and format to the raw responses, and asks for a new answer. This tests ranking, format and the answering prompt, but not which searches an agent would choose. A request without a recording stops the run. We tried letting the agent search freely against a recording: 61 of its 72 requests had none, because it words its searches differently each time.

**The shared Keenable pool.** Live searches are sent one query per 2 s (`--interval`) and wait while fewer than 420 requests are left, because the gateway rations below 400 (`--floor`). A gateway only knows the count from its own last request, so the run reads `--stats-url` and the arms' own gateways and uses the lowest. That wait is left out of the times. `--max-searches` is a hard stop.

## Development comparisons in the Artificial Analysis setup (Dec 23, 2026)

Small paired runs used to choose changes, not benchmark results to quote. The agent was GPT-5.6 Luna at medium effort with up to 25 turns, graded by GPT-6.1 Terra with the published prompts, and Keenable's keyless pool behind the gateway. Search results naming a benchmark or repeating a question were removed for every version.

| Benchmark | Before (`d112fbf`) | After, standard | After, `depth: deep` |
|---|---|---|---|
| DeepSearchQA, 40 questions, mean F1 | 87.0 | 90.8 (6 better, 2 worse) | not run on all 40 |
| DeepSearchQA, first 20 of those | 88.2 | 91.9 | 90.0 |
| BrowseComp, 14 questions correct | not run | 11 | 11 |
| Omniscience questions, 45 correct | not run | 35 (37 with an `objective`) | 40 (always with one) |

The DeepSearchQA gain has a 95% interval of -1.1 to +10.6 points, so it is likely but not proven. The deep search model was Muse Glimmer 1.5 30B, run locally. Deep searches made about twice as many provider requests and took 2 to 3 times as long, which is why `standard` was the default. `depth: deep` was removed on Dec 28, 2026: in a later test, agents found no more answers with it than by searching again themselves. None of this is a run by Artificial Analysis, whose grader and question sample can score differently.

## Agent track: up to 10 searches per question (Dec 22, 2026, commit `61ceb85`)

`run_agent.py` rebuilds upstream's `runs/agent-2026-11`: a Haiku 5.5 agent with one `search` tool answers FRAMES, DeepSearchQA and BrowseComp questions with up to 10 searches. "Correct and supported" means the answer is right and the search results state it. DeepSearchQA scores are F1.

All 948 questions that need search: 360 FRAMES, 308 DeepSearchQA, 280 BrowseComp. The gateway (`KEENABLE_ENABLED=true`) and the bare Keenable API ran in the same harness from one queue, both arms of a question next to each other and in alternating order. Published rows cover the same questions but come from upstream's own harness in November.

| | Correct and supported (95% range) | Correct | FRAMES | DeepSearchQA | BrowseComp | Searches | Search p50 / p90 |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Gateway, our harness** | **67.8** (65.5-70.2) | **71.8** | 66.4 | 74.3 | 62.5 | 4.9 | 0.32 / 0.59 s |
| Keenable API, our harness | 67.3 (64.8-69.8) | 70.8 | 68.3 | 73.9 | 58.6 | 4.7 | 0.39 / 0.51 s |
| Parallel, published | 64.6 (62.5-66.7) | 71.5 | 68.6 | 63.1 | 61.1 | 4.8 | 2.70 / 3.84 s |
| Keenable, published | 63.0 (60.7-65.3) | 71.2 | 70.0 | 65.4 | 51.4 | 4.5 | 0.30 / 0.81 s |
| Exa, published | 57.9 (55.5-60.4) | 68.0 | 67.2 | 57.4 | 46.4 | 4.8 | 0.53 / 1.25 s |
| Perplexity, published | 57.0 (54.9-59.2) | 66.6 | 68.9 | 53.6 | 45.4 | 4.8 | 0.26 / 0.31 s |
| cloro, published | 45.6 (43.3-47.8) | 51.0 | 68.3 | 33.2 | 30.0 | 6.0 | 14.16 / 30.50 s |
| Brave, published | 44.5 (42.5-46.7) | 51.1 | 65.3 | 25.0 | 39.3 | 6.5 | 1.33 / 1.57 s |

The set columns show correct and supported. Tavily, Firecrawl, You.com, SerpApi and two further variants scored 24.6 to 38.6.

- **The gateway adds no measurable accuracy to Keenable.** It scored +0.6 against the bare API (95% range -2.0 to +3.1; 88 wins, 88 losses), and +1.1 (-1.2 to +3.4) on correctness alone. No question set differs measurably either. This was the main comparison, fixed before any score was seen.
- **We do not claim to beat Parallel.** The gateway is level with it on correctness: +0.3 (-2.1 to +2.9). It is +3.2 (+0.5 to +6.0) on correct and supported, but our support check is more lenient: the Keenable API scored 4.2 points above its own published row on that measure and 0.4 below it on correctness.
- **Exa and Perplexity:** the gateway is ahead on correctness by 3.9 (+1.0 to +6.8) and 5.3 (+2.5 to +8.1). Harness and date still differ.
- **Speed and size:** against the bare API, the gateway's median search was faster and its slowest searches were slower (p95 0.92 against 0.60 s). The API client opened a new connection for every search, which accounts for some of its time. The agent read 4% less text per question.
- **Without Keenable,** the self-hosted gateway scored 40.0 (34.4-45.6) on a fixed 150-question sample at commit `a13ba6b`. With Keenable at `61ceb85`, the same questions scored 71.8: +31.8 (+24.3 to +39.4).

**AI-written pages are left out.** Keenable's index includes pages it writes itself (`cards.keenable.ai`), and some work out the answer to a specific benchmark question. We don't know how that came about. The gateway now asks Keenable to omit them, as did the API arm here, and the harness would drop any that got through. None did, in 4,597 gateway and 4,482 API searches. An earlier gateway run that included them scored 1.3 points higher overall (within noise) and 5.1 higher on DeepSearchQA (0.9 to 9.5). Published rows may include such pages.

**What this does not show:**

- How the other providers would score in our harness. Only Keenable was run in it.
- Anything about page reading, extraction or rendering. The agent only searches.
- Small differences. The main comparison could miss a gap of 2 to 3 points. It is one run per arm, and the ranges for other comparisons are not corrected for multiple tests.

**Differences from upstream.** Upstream publishes neither its agent harness nor the raw responses, so a published score cannot be replayed.

- **Agent:** the prompt is verbatim, but the agent runs in Pi rather than `claude -p`. Pi adds short model and working-directory sections to the prompt. The tool description is ours. Thinking is `medium`, Claude Code's default.
- **List grader:** upstream's prompt is not public. Ours came within 0.05 of the published score on 93% of 576 published DeepSearchQA answers (mean 45.6 against 43.0).
- **FRAMES grader:** upstream's template. It agreed on 95.5% of 684 published answers and was stricter (70.0 against 73.4).
- **Support check:** Track 3's prompt over all text the agent saw. It rejected 5 to 6% of the correct score; upstream's rejected 10 to 15% for its top four.
- **Leak filter:** also drops results with 15 consecutive question words, mirrors of Hugging Face, this benchmark's own repository and `cards.keenable.ai`.

Scores without question text are in `results/agent_61ceb85/`. The self-hosted scores are in `results/agent_a13ba6b/`. BrowseComp questions and answers must not be published in plain text. Scored rows leave them out, but `<out>.traces/` holds them.

```sh
curl -o /private/path/browse_comp_test_set.csv \
  https://openaipublic.blob.core.windows.net/simple-evals/browse_comp_test_set.csv
python3 benchmarks/run_agent.py run --dataset-dir benchmarks/repos/web-search-api-benchmark --n 948 \
  --browsecomp /private/path/browse_comp_test_set.csv --base http://127.0.0.1:8890 \
  --arm "$(git rev-parse --short HEAD) keenable=true" --out /private/path/gateway.jsonl
python3 benchmarks/run_agent.py run --dataset-dir benchmarks/repos/web-search-api-benchmark --n 948 \
  --browsecomp /private/path/browse_comp_test_set.csv --provider keenable --out /private/path/api.jsonl
python3 benchmarks/run_agent.py report --dataset-dir benchmarks/repos/web-search-api-benchmark --n 948 \
  benchmarks/results/agent_61ceb85/*.jsonl
```

These commands run one arm after the other; our interleaving script is not included. Each arm makes about 4,500 searches and takes about 50 minutes with 6 agents. It needs `pi` with an Anthropic subscription login, and the API arm needs `KEENABLE_API_KEY`. Leave out `--n 948` for the 150-question sample.
