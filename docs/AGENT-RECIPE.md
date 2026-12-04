# Operating legends-dataforseo

This is an on-demand module recipe, not a registered skill. The central `cto-legends` router owns discovery (`skills/cto-legends/SKILL.md`).

## Readiness

1. Run `legends-dataforseo doctor` (or `python -m legends_dataforseo doctor`). This is offline, free, and verifies Python 3.11+, the local route registry, and whether `DATAFORSEO_LOGIN` (or `DATAFORSEO_USERNAME`) and `DATAFORSEO_PASSWORD` are configured in the environment.
2. Explore operations and baseline cost estimates offline before any live call:
   - `legends-dataforseo routes`
   - `legends-dataforseo route <operation>`
   - `legends-dataforseo estimate <operation> [--tasks N] [--depth D] [--items I] [--keyword "<query>"]`
3. For authorized live requests, ensure `DATAFORSEO_LOGIN` and `DATAFORSEO_PASSWORD` are set in the environment, then verify authentication with the no-charge account probe: `legends-dataforseo doctor --live`.
4. All named CLI commands (`serp`, `ai-mode`, `llm-scraper`, `llm-responses`, `llm-mentions`, `maps`, `business`, `demand`, `competitors`, `ranked-keywords`, `relevant-pages`, `domain-tech`, `content-analysis`) and `call` preview offline by default (`preview: true`, with `baseline_cost_usd` on named routes; `--dry-run` is accepted explicitly and fails closed if combined with `--execute`). Paid POST requests require `--execute`, `--estimated-cost-usd <USD>`, and `--max-cost-usd <USD>`.

## CLI and Python Workflow Reference

| Goal | CLI Command | Python API | Notes |
|---|---|---|---|
| Offline readiness check | `legends-dataforseo doctor` | `credential_status()`, `load_routes()` | Returns `0` offline; reports Python, route count, and credential presence without secret values |
| Live auth check (free) | `legends-dataforseo doctor --live` | `api_request("/appendix/user_data")` | Verifies account auth via `/appendix/user_data` without printing login/account body |
| List route catalog | `legends-dataforseo routes` | `load_routes()` | Lists all 101 registered DataForSEO v3 operations across `serp`, `labs`, `ai_optimization`, `domain_analytics`, `content_analysis`, `backlinks`, `on_page`, `business_data`, `keywords_data`, and `appendix` with `mode` (`live`, `standard_queue`, `free`) |
| Inspect single route | `legends-dataforseo route <op>` | `route_for(op)` | Shows path, HTTP method, charged flag, and baseline estimate model |
| Estimate baseline cost | `legends-dataforseo estimate <op> --tasks N --depth D [--keyword "<query>"]` | `estimate_cost(op, tasks=N, depth=D, items=I, keyword=None)` | Offline advisory baseline; applies DataForSEO's 5x Google organic search-operator surcharge (`site:`, `inurl:`, `filetype:`, etc.) when `--keyword` / `keyword` is given |
| Google Organic SERP | `legends-dataforseo serp "<query>" [--location-code 2840] [--location-name "..."] [--depth 10] [--consensus-provider firecrawl\|none] [--country US] [--local-maps-check]` | `serp(keyword, location_code=2840, location_name=None, depth=10, consensus_provider="firecrawl", ...)` | Always sends `resolve_poisoned_results` (decoy defense), unmasks `/goto` organic URLs from `breadcrumb` (then the closed `website_name` platform allowlist), and verifies every protected SERP (both `from_web > 0` and `from_web == 0`) through the independent SERP Truth Gate (default: Firecrawl `/v2/search`, 2 credits). Stamps `serp_integrity.verified` with `verified_basis` (`independent_consensus` or `independent_consensus_repaired`) and fails closed: provider-only signals are never sufficient and an unverified SERP raises `UnverifiedSerpError` (CLI exit 2) unless `--allow-unverified`. Supports `--max-poison-retries`, `--local-maps-check`, and `--labs-fallback`. Never feed a SERP with `verified` not true to scraping or prospecting. |
| Queued Google Organic | `legends-dataforseo call /serp/google/organic/task_post --body-file tasks.json`, then `wait /serp/google/organic/task_get/advanced/<id>` | `api_request("/serp/google/organic/task_post", tasks, confirm=True)`, `wait_task(...)` | `task_post` gets `resolve_poisoned_results: true` enforced; `task_get` results are normalized and stamped like live pulls (`serp-task-post`, `serp-task-get` routes) |
| Google AI Mode SERP | `legends-dataforseo ai-mode "<query>" [--mode advanced\|html] [--expand-citations] [--calculate-rectangles]` | `ai_mode(keyword, mode="advanced", ...)` | Live Google AI Mode SERP (`advanced` structured JSON or `html` raw page); standard queue routes `ai-mode-task-post`, `ai-mode-task-get`, `ai-mode-task-get-html` also registered for `wait` |
| AI Optimization LLM Scraper | `legends-dataforseo llm-scraper "<query>" --provider chatgpt\|gemini [--mode advanced\|html] [--force-web-search] [--expand-citations]` | `llm_scraper(keyword, provider="chatgpt", mode="advanced", ...)` | Live ChatGPT and Gemini consumer search scrapers (`advanced` markdown/sources/fan-out queries or `html`); 180 s default timeout (`AI_TIMEOUT_S`); 1 task per live call; pass `--force-web-search` (`force_web_search=True`) on ChatGPT when live web citations (`sources` / `search_results`) are required (without it ChatGPT may answer from parametric memory with empty `sources`); standard queue routes `llm-scraper-{chatgpt,gemini}-task-{post,get,get-html}` also registered |
| AI Optimization LLM Responses | `legends-dataforseo llm-responses "<prompt>" --provider chatgpt\|claude\|gemini\|perplexity --model-name "<model>" [--web-search] [--use-reasoning]` | `llm_responses(user_prompt, provider="chatgpt", model_name=..., ...)` | Live structured model responses and citations; check free model lists first via `call /ai_optimization/<provider>/llm_responses/models --execute` (`llm-models-*`); standard queue routes registered for ChatGPT, Claude, and Gemini |
| AI Optimization LLM Mentions | `legends-dataforseo llm-mentions "<target>" [--endpoint target-metrics-lite\|top-domains-lite\|top-pages-lite\|top-brands-lite\|top-brand-categories-lite\|multi-target\|historical\|timeseries-delta\|timeseries-new-lost\|...] [--platform google\|chat_gpt] [--target-type keyword\|domain\|url]` | `llm_mentions(target, endpoint="target-metrics-lite", ...)` | Covers all 15 live LLM Mentions endpoints (full + flattened `_lite`, brands, brand categories, multi-target, historical, timeseries delta/new-lost). Omit `--platform` for both Google AI Overview and ChatGPT (`chat_gpt` is US/English only). Pricing warning: flattened `_lite` endpoints carry the exact same `$0.10/task + $0.001/row` pricing as full LLM Mentions (not discounted) |
| Google Maps Live SERP | `legends-dataforseo maps "<query>" --location-coordinate "<lat,lng,z>"` | `maps(keyword, location_coordinate=..., depth=100, ...)` | Coordinate-pinned Maps SERP; add execution and cost flags to send |
| Google Business Profile | `legends-dataforseo business "<cid:ID\|place_id:ID\|query>"` | `business(keyword=..., target=..., location_code=2840, ...)` | Live `my_business_info` lookup; queued GBP uses `business-task-post` / `business-task-get` |
| Keyword Demand Overview | `legends-dataforseo demand "<kw1>" "<kw2>" ...` | `demand(keywords=[...], location_code=2840, ...)` | DataForSEO Labs keyword overview (volume, CPC, competition, intent) |
| SERP Competitors (Labs) | `legends-dataforseo competitors "<kw1>" "<kw2>" [--item-limit 20]` | `competitors(keywords=[...], location_code=2840, limit=20, filters=None, ...)` | DataForSEO Labs SERP competitors across a keyword list (supports numeric `["keywords_count", ">=", 5]` filters) |
| Ranked Keywords (Labs) | `legends-dataforseo ranked-keywords "<domain>" [--item-limit 100]` | `ranked_keywords(target, location_code=2840, limit=100, filters=None, ...)` | DataForSEO Labs ranked keywords and resolved inner URLs for a domain |
| Relevant Pages (Labs) | `legends-dataforseo relevant-pages "<domain>" [--item-limit 100]` | `relevant_pages(target, location_code=2840, limit=100, filters=None, ...)` | DataForSEO Labs top ranking pages and organic traffic metrics for a domain |
| Domain Analytics (Tech + WHOIS) | `legends-dataforseo domain-tech "<domain>"`, or `call /domain_analytics/whois/overview/live --body-file ...` | `domain_technologies(target, ...)` | Tech stack, metadata, and contact discovery (`domain-technologies`, `domains-by-technology`, `domains-by-html-terms`, `aggregation-technologies`, `technologies-summary`, `technology-stats`) plus enriched `whois-overview` |
| Content Analysis (Citations & Sentiment) | `legends-dataforseo content-analysis "<keyword>" --endpoint summary\|sentiment\|search\|rating-distribution\|phrase-trends` (or `--endpoint category-trends --category-code <ID> --date-from YYYY-MM-DD`) | `content_analysis(keyword, endpoint="summary", ...)` | Web citation inventory, sentiment polarity/emotion distributions, rating breakdowns, and phrase/category time-series trends |
| Generic v3 Endpoint | `legends-dataforseo call <path> [--body-file tasks.json]` | `api_request(path, payload, confirm=True, ...)` | Supports any documented v3 relative path (and explicit `.ai` suffix) |
| Bounded Task Polling | `legends-dataforseo wait <task_get_path> [--execute]` | `wait_task(path, max_attempts=5, interval=5, ...)` | Performs only GET retrievals on saved task IDs across organic, Maps, GBP, reviews, AI Mode, LLM Scraper, and LLM Responses queues; never submits or retries POSTs |
| Inspect Saved Response | `legends-dataforseo view <file.json> [--summary] [--select PATH] [--limit N]` | `response_view(data, summary=..., select=..., limit=...)` | Offline inspection and projection of saved JSON responses |
| Official Docs Discovery | `legends-dataforseo docs sections\|index\|search\|read [--offline]` | `docs_sections()`, `docs_index()`, `docs_search()`, `docs_read()` | Fetches or reads cached official `docs.dataforseo.com/v3` Markdown |
| Research Evidence Bank | `legends-dataforseo evidence export\|verify\|inventory\|find\|view\|reuse` | `legends_dataforseo.evidence` (`export`, `verify`, `assess_reuse`, `inventory`, `view`) | Content-addressed offline evidence packages with SHA-256 verification |

## DataForSEO Labs Word-Count Numeric Filters

DataForSEO Labs supports numeric word-count filtering on keyword discovery endpoints (`keyword_ideas`, `keywords_for_site`, `keyword_suggestions`, `keywords_for_categories`, `top_searches`) via `keyword_properties.words_count` (type `num`; operators `=`, `<>`, `<`, `<=`, `>`, `>=`):

```json
[
  {
    "target": "example.com",
    "location_code": 2840,
    "language_code": "en",
    "filters": [
      ["keyword_properties.words_count", ">=", 3],
      "and",
      ["keyword_info.search_volume", ">=", 50]
    ],
    "limit": 50
  }
]
```

Preview with `legends-dataforseo call /dataforseo_labs/google/keywords_for_site/live --body-file filters.json --dry-run` before passing `--execute --estimated-cost-usd <USD> --max-cost-usd <USD>`. On `serp_competitors`, use `["keywords_count", ">=", 5]` to filter domains by shared keyword count.

## EDR and Security Guardrails

1. **Zero Hidden Consoles or Bypass Wrappers**: Never spawn hidden consoles, execution-policy bypass shell wrappers, or background localhost daemons. Invoke `legends-dataforseo` or `python -m legends_dataforseo` directly as a standard foreground process.
2. **Strict Environment-Only Credential Loading**: Never read local browser profile databases, DPAPI stores, or third-party credential files outside the project workspace. Read `DATAFORSEO_LOGIN` (or `DATAFORSEO_USERNAME`), `DATAFORSEO_PASSWORD`, and `FIRECRAWL_API_KEY` strictly from the environment (process env, or the Windows user environment unless `FIRECRAWL_DISABLE_USER_ENV=1` for the Firecrawl key). `doctor` reports only the boolean `firecrawl_api_key_configured`, never the value.
3. **Zero Secret or Private Account Exposure**: Never print credential values, raw `/appendix/user_data` account bodies, or private client queries into public logs or committed Markdown receipts.
4. **Single-Request Transport, Timeout Semantics & Fail-Closed File Output**: Never retry a paid POST request automatically or hide a returned task ID. `--timeout` applies per HTTP request (on `serp`, each transient retry, decoy re-pull, and Firecrawl consensus check gets its own request timeout rather than sharing a single aggregate wall-clock cap). `--output <path>` reserves a single new 0-byte file before HTTP (`O_CREAT | O_EXCL`) and refuses existing files, symlinks, or NTFS junctions (`FileExistsError`/`ValueError`); normal error exits unlink an empty reservation, while a hard process kill (`SIGKILL`/`TerminateProcess`) leaves an orphaned 0-byte file that blocks reusing that path until removed.
5. **HTTPS-Only No-Redirect Transport**: DataForSEO API traffic targets `https://api.dataforseo.com/v3` with HTTP redirects refused (`_NoRedirect`) so Basic Auth headers can never follow a redirect to another host. The one additional outbound destination is the independent SERP Truth Gate default consensus check, `POST https://api.firecrawl.dev/v2/search` (Bearer `FIRECRAWL_API_KEY`, HTTPS-only, redirects refused, 2 credits); previews and caller-supplied independent views make no Firecrawl call.
