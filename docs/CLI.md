# CLI guide

Run `legends-dataforseo --help` or `python -m legends_dataforseo --help`.
Output is JSON. Successful commands exit `0`; input, credential, or transport
errors exit `2` and write a sanitized error to stderr. Returned per-task errors
remain in the provider envelope; inspect them even when the command exits `0`.

## Offline commands

```sh
legends-dataforseo doctor
legends-dataforseo routes
legends-dataforseo route maps-task-post
legends-dataforseo estimate maps --tasks 9 --depth 100
legends-dataforseo estimate serp --tasks 1 --depth 10 --keyword "site:reddit.com auto repair"
legends-dataforseo serp "technical SEO" --location-code 2840 --location-name "United States" --device desktop --os windows --max-poison-retries 2 --labs-fallback
legends-dataforseo ai-mode "technical SEO" --mode html --expand-citations --dry-run
legends-dataforseo llm-scraper "best crm for agencies" --provider chatgpt --force-web-search --dry-run
legends-dataforseo llm-scraper "best crm for agencies" --provider gemini --mode html --dry-run
legends-dataforseo llm-responses "Compare top Python web frameworks" --provider claude --model-name claude-sonnet-4-5 --use-reasoning --dry-run
legends-dataforseo llm-mentions "technical seo" --endpoint target-metrics-lite --platform google --dry-run
legends-dataforseo llm-mentions "chatgpt" "claude" --endpoint multi-target --dry-run
legends-dataforseo llm-mentions "example.com" --target-type domain --endpoint timeseries-delta --date-from 2026-01-01 --date-to 2026-06-01 --group-range month --dry-run
legends-dataforseo demand "technical SEO" "local SEO"
legends-dataforseo competitors "technical SEO" "local SEO" --item-limit 20
legends-dataforseo ranked-keywords "example.com" --item-limit 100
legends-dataforseo relevant-pages "example.com" --item-limit 100
legends-dataforseo domain-tech "example.com" --dry-run
legends-dataforseo content-analysis "technical seo" --endpoint sentiment --dry-run
legends-dataforseo content-analysis --endpoint category-trends --category-code 10001 --date-from 2026-01-01 --dry-run
legends-dataforseo maps "coffee" --location-coordinate "40.7128,-74.0060,15z"
legends-dataforseo business "cid:1234567890123456789" --location-code 2840 --location-name "United States"
```

Named request commands preview offline by default (and accept explicit `--dry-run`,
which fails closed if combined with `--execute`), emitting the exact v3 path,
task body, and `baseline_cost_usd` preflight estimate. The `serp` preview includes a
`truth_gate` block (`consensus_provider`, `country`, `local_maps_check`); on
`--execute` the default Truth Gate also calls
`https://api.firecrawl.dev/v2/search` using `FIRECRAWL_API_KEY` from the
environment (set `FIRECRAWL_DISABLE_USER_ENV=1` to disable the Windows
user-environment fallback). `doctor` reports the boolean
`firecrawl_api_key_configured` without printing the key. The 110-route registry
includes endpoint descriptions beyond the named helpers (`serp`, `ai-mode`,
`llm-scraper`, `llm-responses`, `llm-mentions`, `maps`, `demand`, `business`,
`competitors`, `ranked-keywords`, `relevant-pages`, `domain-tech`, and
`content-analysis`); use `legends-dataforseo call <path>` for any additional
documented v3 route. Discovery is not a promise that every route has its own
command or has been live-tested.

`docs search`, `docs index`, `docs sections`, and `docs read` discover official
documentation without credentials or charges. They use the network unless a
fresh cache exists or `--offline` is specified. [Discovery guide](DISCOVERY.md).

## Generic endpoints and queues

Preview the included synthetic task file from a source checkout:

```sh
legends-dataforseo call /serp/google/maps/task_post --body-file examples/maps-tasks.json
```

For your own request, supply a UTF-8 JSON array of task objects. Do not put
credentials in it. A body selects POST; no body selects GET. `--method` can make
that choice explicit. Only documented relative DataForSEO v3 paths are accepted.

After approval, add `--execute --estimated-cost-usd <ESTIMATE> --max-cost-usd <CEILING>`
with real reviewed amounts. For a known saved task, replace `<TASK_ID>` below:

```text
legends-dataforseo call /serp/google/maps/task_get/advanced/<TASK_ID> --execute
```

The CLI still needs `--execute` to send a retrieval request. Registered task
retrieval GETs do not require paid cost flags. Keep the returned task ID and
status; polling and retry decisions belong to the caller.

## Execution options

| Option | Meaning |
| --- | --- |
| `--dry-run` | Preview the exact v3 path, JSON body, and baseline estimate offline (default when `--execute` is omitted; cannot be combined with `--execute`). |
| `--execute` | Send this request; absent means preview. |
| `--estimated-cost-usd` | Reviewed estimate for the entire request. Required for paid POST execution. Google organic SERP calls floor this against the task depth, mandatory `resolve_poisoned_results` page, and any 5x search-operator surcharge (`site:`, `inurl:`, `intitle:`, `filetype:`, etc.). |
| `--max-cost-usd` | Local estimate ceiling, not a provider billing cap. Required for paid POST execution. |
| `--timeout` | Per-HTTP-request timeout in seconds; default 300 on SERP paths (resolved pulls can take 66 s+), 180 on AI Optimization paths (up to 120 s execution time), 90 elsewhere. In `serp`, this applies per HTTP request across transient retries, poison re-pulls, and Firecrawl consensus (not an aggregate wall-clock cap). |
| `--mode` | Output mode for `ai-mode` and `llm-scraper`: `advanced` (structured JSON) or `html` (raw HTML page). |
| `--provider` | Target AI platform for `llm-scraper` (`chatgpt`, `gemini`) or `llm-responses` (`chatgpt`, `claude`, `gemini`, `perplexity`). |
| `--model-name` | Required provider model identifier for `llm-responses` (inspect free `llm-models-*` routes). |
| `--endpoint` | Sub-endpoint selector for `llm-mentions` (15 lanes, default `target-metrics-lite`; note flattened `_lite` endpoints carry the exact same `$0.10/task + $0.001/row` pricing as full LLM Mentions) or `content-analysis` (6 lanes, default `summary`). |
| `--target-type` | Positional target entity type for `llm-mentions` (`keyword`, `domain`, or `url`; default `keyword`). |
| `--platform` | Optional AI platform filter for `llm-mentions` (`google` or `chat_gpt`; omit for both; `chat_gpt` passes international country/language pairs through to DataForSEO). |
| `--force-web-search` | Force live web search on `llm-scraper` (ChatGPT only; required when live web citations in `sources` / `search_results` are needed, as ChatGPT may otherwise answer from parametric memory) or `llm-responses` (ChatGPT/Claude). |
| `--expand-citations` | Expand citation drawers in raw HTML output on `ai-mode --mode html` and `llm-scraper --mode html`. |
| `--calculate-rectangles` | Include element bounding rectangles on `ai-mode --mode advanced`. |
| `--web-search` | Enable web search grounding on `llm-responses` (`chatgpt`, `claude`, `gemini`). |
| `--web-search-country` | 2-letter ISO country code for `llm-responses` web search (`chatgpt`, `claude`, `perplexity`). |
| `--web-search-city` | City filter for `llm-responses` web search (`chatgpt`, `claude`). |
| `--use-reasoning` | Enable model reasoning mode on `llm-responses` (`claude`, `gemini`). |
| `--max-output-tokens` | Maximum response tokens for `llm-responses`. |
| `--temperature` / `--top-p` | Sampling controls for `llm-responses`. |
| `--system-message` | System instruction string for `llm-responses`. |
| `--date-from` / `--date-to` | ISO dates (`YYYY-MM-DD`) for `llm-mentions` (`historical`, `timeseries-delta`, `timeseries-new-lost`) and `content-analysis` (`phrase-trends`, `category-trends`). |
| `--group-range` | Timeseries interval (`day`, `week`, `month`, `year`) for `llm-mentions` `timeseries-delta` and `timeseries-new-lost`. |
| `--links-scope` | Link source scope (`sources` or `search_results`) for `llm-mentions` top-domains and top-pages lanes. |
| `--category-code` | Required positive integer Google category code for `content-analysis --endpoint category-trends`. |
| `--date-group` | Trend grouping (`day`, `week`, `month`) for `content-analysis` trend lanes. |
| `--offset` | Pagination offset for supported `llm-mentions` lanes. |
| `--tag` | Optional caller task identifier (at most 255 characters). |
| `--language-code` | Named-helper language code; default `en`. |
| `--location-code` | SERP/demand/business/Labs location code; default `2840`. |
| `--location-name` | Optional canonical location name for `serp` and `business`. |
| `--location-coordinate` | Required Maps coordinate and zoom value. |
| `--depth` | Live `serp` result depth (`1..200`, default 10) or `maps` result depth (`1..700`, default 100). Standard-queue organic tasks via `call` or `serp_bulk(mode="queue")` support `1..700`. |
| `--keyword` | Optional `estimate` keyword for Google organic SERP routes; applies the 5x search-operator surcharge when present. |
| `--device` | Optional `serp` device (`desktop` or `mobile`). |
| `--os` | Optional `serp` operating system filter. |
| `--max-poison-retries` | Bounded SearchGuard poison and `suspect_decoy` re-pulls for `serp` within cumulative `--max-cost-usd`; default 2. |
| `--no-resolve-poisoned` | UNPROTECTED. Send `resolve_poisoned_results: false` on `serp`. Refused unless `LEGENDS_DFS_ALLOW_POISONED=1`; results are stamped `integrity: unprotected`, `verified: false`. Resolve is mandatory since 0.1.12 (one extra SERP page per task). |
| `--bulk-research` | Bulk research caller opt-out on `serp` and `call`. Explicitly sends `resolve_poisoned_results: false` on Google organic SERP requests without requiring `LEGENDS_DFS_ALLOW_POISONED=1`, skips Truth Gate verification and decoy retries, and stamps results `integrity: unprotected`, `verified: false`. Never use for paid client or dossier reports. |
| `--allow-unverified` | Print an unverified `serp` result instead of failing. By default an unverified SERP exits 2 with `UnverifiedSerpError` and the stamped response; use only to inspect it. |
| `--verify-no-swap` | Add one verification pull on `serp` when resolve swapped nothing (`from_web = 0`); doubles cost on clean SERPs. Off by default. If `--max-cost-usd` cannot cover the second pull, verification is `failed` and the SERP fails closed. |
| `--consensus-provider` | Independent SERP Truth Gate provider for `serp` (`firecrawl` default, or `none` which fails closed unless `--allow-unverified`). The default calls `https://api.firecrawl.dev/v2/search` with `FIRECRAWL_API_KEY` from the environment (process env, or Windows user env unless `FIRECRAWL_DISABLE_USER_ENV=1`; 2 credits per check). |
| `--country` | 2-letter ASCII ISO country code (`^[A-Za-z]{2}$`, validated before any paid request) passed to the independent consensus search provider (default `US`). |
| `--local-maps-check` | Optional DataForSEO Google Maps diagnostic cross-check for local-intent `serp` pulls (+$0.002). |
| `--resolve-goto-urls` / `--no-resolve-goto-urls` | Force or omit `resolve_goto_urls` on `serp`. Default: sent when `--depth` is 10 or less (page-1 pulls, about 2-3 s), omitted for deeper rank tracking (redirect unwrapping can add about 40 s; domains still come from breadcrumb and `website_name`). |
| `--labs-fallback` | Optional DataForSEO Labs competitor cross-verification for `serp` within cumulative `--max-cost-usd`. |
| `--item-limit` | Maximum Lab items (`1..1000`) for `competitors` (default 20), `ranked-keywords` (default 100), and `relevant-pages` (default 100). |
| `--output` | Save full JSON to a new file reserved at 0 bytes before HTTP (`O_CREAT \| O_EXCL`, refusing existing files, symlinks, and NTFS junctions); print a summary. Clean error exits unlink an empty reservation, whereas a hard process kill (`SIGKILL`/`TerminateProcess`) leaves a 0-byte file that blocks reusing the path until removed. |
| `--summary` | Display IDs, statuses and costs without result bodies. |
| `--select` | Select a dotted field; repeat for multiple fields. |
| `--limit` | Limit lists in a labelled display view, preserving full saved JSON. |

`view FILE` applies the same output options to saved JSON with no network.
`wait PATH` previews supported saved-task retrieval; add `--execute` for bounded
GET polling. Bounds: `--attempts`, `--interval`, `--timeout`, `--max-elapsed`.
Returned pending/error task statuses remain visible; exit 0 does not mean a
task is complete. [Save and resume examples](WORKFLOWS.md).

Each subcommand's `--help` lists the options it accepts. Baseline estimates can
become outdated. Standard queue pricing needs a separately reviewed estimate.

[First live request](FIRST-USE.md) · [Credential setup](INSTALL.md#credentials) · [Python API](API.md)

## Offline evidence bank

`legends-dataforseo evidence --help` exposes export, verify, inventory, find,
reuse and view. `python -m legends_dataforseo evidence` and the older
`python -m legends_dataforseo.evidence` support the same commands.
Evidence reuse returns exit 2 when ineligible with explicit reasons; it never
submits or refreshes a request. Inventory errors are reported per package,
without turning incomplete metadata into verified response evidence.
See [the complete client-workspace workflow](RESEARCH-MEMORY.md).
