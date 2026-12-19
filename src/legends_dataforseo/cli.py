"""JSON CLI with offline previews and explicit execution."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import os
import re
import sys
from pathlib import Path

from . import __version__
from ._json import strict_json_loads
from .client import (CONTENT_ANALYSIS_ENDPOINTS, LLM_MENTIONS_ENDPOINTS, MAX_RESPONSE_BYTES,
                     ApiError, CostLimitError, CredentialError, RouteError,
                     _INPUT_ITEM_FIELDS_BY_ROUTE,
                     _build_ai_mode_task, _build_content_analysis_task,
                     _build_domain_technologies_task, _build_llm_mentions_task,
                     _build_llm_responses_task, _build_llm_scraper_task,
                     _enforce_resolve, _is_organic_serp_request_path,
                     _is_web_mode_serp_request_path,
                     _organic_serp_operator_floor, _safe_local_path,
                     _task_has_operator, _web_mode_serp_operator_floor,
                     api_request, competitors, credential_status,
                     estimate_cost, load_routes,
                     ranked_keywords, relevant_pages, route_for, normalize_path,
                     resolve_poisoned_default, serp)
from .serp_integrity import allow_poisoned
from .documentation import DocumentationError, docs_index, docs_read, docs_search, docs_sections
from .output import ResponseFile, response_view, validate_view
from .tasks import retrieval_path, wait_task


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        if isinstance(encoding, str) and encoding.lower().replace("-", "") != "utf8":
            reconfigure = getattr(stream, "reconfigure", None)
            if callable(reconfigure):
                try:
                    reconfigure(encoding="utf-8", errors="replace")
                except (OSError, ValueError, AttributeError):
                    pass


def _output_flags(parser):
    parser.add_argument("--output", type=Path, help="Save full JSON to a NEW file; print a summary")
    parser.add_argument("--summary", action="store_true", help="Show task IDs, statuses and costs without results")
    parser.add_argument("--select", action="append", help="Show a dotted field; repeat for multiple fields")
    parser.add_argument("--limit", type=int, help="Limit displayed lists; full output file is unaffected")


def _execution_flags(parser):
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview exact v3 path, JSON body, and baseline estimate offline (default without --execute)")
    parser.add_argument("--execute", action="store_true", help="Confirm this request may incur charges")
    parser.add_argument("--estimated-cost-usd", type=float, help="Reviewed estimate for this entire request")
    parser.add_argument("--max-cost-usd", type=float, help="Local preflight ceiling; not a provider billing cap")
    parser.add_argument("--timeout", type=float, default=None,
                        help="Seconds; default 300 for SERP, 180 for AI Optimization, else 90")
    _output_flags(parser)


def main(argv=None) -> int:
    _ensure_utf8_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["evidence"]:
        from .evidence import main as evidence_main
        return evidence_main(argv[1:])
    parser = argparse.ArgumentParser(prog="legends-dataforseo", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("routes", help="Offline operation registry")
    sub.add_parser("evidence", help="Offline export, inventory, verify, reuse, and view")
    route = sub.add_parser("route")
    route.add_argument("operation")
    estimate = sub.add_parser("estimate", help="Offline baseline estimate")
    estimate.add_argument("operation")
    estimate.add_argument("--tasks", type=int, default=1)
    estimate.add_argument("--depth", type=int, default=0)
    estimate.add_argument("--items", type=int, default=0)
    estimate.add_argument("--keyword", default=None, help="Optional Google organic SERP keyword (detects 5x operators)")
    doctor = sub.add_parser("doctor", help="Installation and credential presence; no values")
    doctor.add_argument("--live", action="store_true", help="Also make a no-charge account authentication probe")
    call = sub.add_parser("call", help="Preview or execute a documented v3 endpoint")
    call.add_argument("path")
    call.add_argument("--method", choices=["GET", "POST"], default=None)
    call.add_argument("--body-file", type=Path, help="UTF-8 JSON task array; do not include credentials")
    call.add_argument("--bulk-research", action="store_true", default=False,
                      help="Bulk research caller opt-out: explicitly send resolve_poisoned_results=false on "
                           "Google organic SERP requests (results stamped unprotected/unverified)")
    _execution_flags(call)
    for name in ("serp", "maps", "demand", "business", "competitors", "ranked-keywords", "relevant-pages"):
        command = sub.add_parser(name, help="Preview a " + name + " task; --execute sends it")
        command.add_argument("keywords", nargs="+" if name in ("demand", "competitors") else 1)
        command.add_argument("--language-code", default="en")
        if name == "maps":
            command.add_argument("--location-coordinate", required=True)
        else:
            command.add_argument("--location-code", type=int, default=2840)
            if name in ("serp", "business"):
                command.add_argument("--location-name", default=None)
        if name in ("serp", "maps"):
            command.add_argument("--depth", type=int, default=100 if name == "maps" else 10)
        if name == "serp":
            command.add_argument("--device", choices=["desktop", "mobile"], default=None)
            command.add_argument("--os", default=None)
            command.add_argument("--max-poison-retries", type=int, default=2,
                                 help="Automatic retries when SearchGuard poison canaries are detected")
            command.add_argument("--labs-fallback", action="store_true",
                                 help="Cross-verify SERP competitors via DataForSEO Labs when wrapped or poisoned")
            command.add_argument("--no-resolve-poisoned", action="store_true",
                                 help="UNPROTECTED: skip resolve_poisoned_results; refused unless "
                                      "LEGENDS_DFS_ALLOW_POISONED=1, results stamped unprotected")
            command.add_argument("--bulk-research", action="store_true", default=False,
                                 help="Bulk research caller opt-out: explicitly send resolve_poisoned_results=false "
                                      "(no LEGENDS_DFS_ALLOW_POISONED required; skips Truth Gate, results stamped unprotected)")
            command.add_argument("--allow-unverified", action="store_true",
                                 help="Return an unverified SERP (verified=false) instead of failing closed")
            command.add_argument("--resolve-goto-urls", dest="resolve_goto_urls", action="store_true", default=None,
                                 help="Send resolve_goto_urls=true (default only when --depth <= 10)")
            command.add_argument("--no-resolve-goto-urls", dest="resolve_goto_urls", action="store_false",
                                 help="Omit resolve_goto_urls (domains still come from breadcrumb/website_name)")
            command.add_argument("--verify-no-swap", action="store_true", default=False,
                                 help="Add one verification pull when resolve swapped nothing (doubles cost)")
            command.add_argument("--consensus-provider", choices=["firecrawl", "none"], default="firecrawl",
                                 help="Independent SERP Truth Gate provider (default: firecrawl; none fails closed)")
            command.add_argument("--country", default="US",
                                 help="Country code for independent consensus search (default: US)")
            command.add_argument("--local-maps-check", action="store_true", default=False,
                                 help="Cross-check local-intent organic SERPs against Google Maps results (+$0.002)")
        if name in ("competitors", "ranked-keywords", "relevant-pages"):
            command.add_argument("--item-limit", type=int, default=20 if name == "competitors" else 100,
                                 help="Maximum Lab items to request in task payload")
        _execution_flags(command)
    ai_mode_cmd = sub.add_parser("ai-mode", help="Preview a Google AI Mode SERP task (advanced or html); --execute sends it")
    ai_mode_cmd.add_argument("keyword", help="Search query (up to 700 characters)")
    ai_mode_cmd.add_argument("--mode", choices=["advanced", "html"], default="advanced",
                             help="Structured JSON ('advanced') or raw HTML ('html')")
    ai_mode_cmd.add_argument("--language-code", default="en")
    ai_mode_cmd.add_argument("--location-code", type=int, default=2840)
    ai_mode_cmd.add_argument("--location-name", default=None)
    ai_mode_cmd.add_argument("--location-coordinate", default=None)
    ai_mode_cmd.add_argument("--device", choices=["desktop", "mobile"], default=None)
    ai_mode_cmd.add_argument("--os", default=None)
    ai_mode_cmd.add_argument("--expand-citations", action="store_true",
                             help="Expand citation drawers in raw HTML output (html mode only)")
    ai_mode_cmd.add_argument("--calculate-rectangles", action="store_true",
                             help="Include SERP element bounding rectangles (advanced mode only)")
    ai_mode_cmd.add_argument("--tag", default=None)
    _execution_flags(ai_mode_cmd)

    scraper_cmd = sub.add_parser("llm-scraper", help="Preview a ChatGPT or Gemini LLM Scraper task (advanced or html); --execute sends it")
    scraper_cmd.add_argument("keyword", help="Query prompt for ChatGPT or Gemini search (up to 2000 characters)")
    scraper_cmd.add_argument("--provider", choices=["chatgpt", "chat_gpt", "gemini"], default="chatgpt",
                             help="Target AI search platform (default: chatgpt)")
    scraper_cmd.add_argument("--mode", choices=["advanced", "html"], default="advanced",
                             help="Structured JSON ('advanced') or raw HTML ('html')")
    scraper_cmd.add_argument("--language-code", default="en")
    scraper_cmd.add_argument("--location-code", type=int, default=2840)
    scraper_cmd.add_argument("--location-name", default=None)
    scraper_cmd.add_argument("--location-coordinate", default=None, help="Gemini LLM Scraper coordinate override")
    scraper_cmd.add_argument("--force-web-search", action="store_true",
                             help="Force web search retrieval (ChatGPT LLM Scraper only)")
    scraper_cmd.add_argument("--expand-citations", action="store_true",
                             help="Expand citation drawers in HTML output (html mode only)")
    scraper_cmd.add_argument("--tag", default=None)
    _execution_flags(scraper_cmd)

    responses_cmd = sub.add_parser("llm-responses", help="Preview a live LLM Responses task across ChatGPT, Claude, Gemini, or Perplexity")
    responses_cmd.add_argument("prompt", help="User prompt sent to the LLM")
    responses_cmd.add_argument("--provider", choices=["chatgpt", "chat_gpt", "claude", "gemini", "perplexity"],
                               default="chatgpt", help="LLM platform (default: chatgpt)")
    responses_cmd.add_argument("--model-name", required=True,
                               help="Provider model identifier (inspect free llm-models-<provider> routes)")
    responses_cmd.add_argument("--max-output-tokens", type=int, default=None)
    responses_cmd.add_argument("--temperature", type=float, default=None)
    responses_cmd.add_argument("--top-p", type=float, default=None)
    responses_cmd.add_argument("--web-search", action="store_true",
                               help="Enable web search grounding (chatgpt, claude, gemini)")
    responses_cmd.add_argument("--force-web-search", action="store_true",
                               help="Force web search grounding (chatgpt, claude)")
    responses_cmd.add_argument("--web-search-country", default=None,
                               help="2-letter ISO country code for web search (chatgpt, claude, perplexity)")
    responses_cmd.add_argument("--web-search-city", default=None,
                               help="City name for web search (chatgpt, claude)")
    responses_cmd.add_argument("--use-reasoning", action="store_true",
                               help="Enable model reasoning mode (claude, gemini)")
    responses_cmd.add_argument("--system-message", default=None)
    responses_cmd.add_argument("--tag", default=None)
    _execution_flags(responses_cmd)

    mentions_cmd = sub.add_parser("llm-mentions", help="Preview an AI Optimization LLM Mentions task (full or _lite variants)")
    mentions_cmd.add_argument("targets", nargs="+", help="One or more target keywords, domains, or URLs")
    mentions_cmd.add_argument("--endpoint", choices=sorted(LLM_MENTIONS_ENDPOINTS), default="target-metrics-lite",
                              help="LLM Mentions endpoint lane (default: target-metrics-lite)")
    mentions_cmd.add_argument("--target-type", choices=["keyword", "domain", "url"], default="keyword",
                              help="Entity kind for positional targets (default: keyword)")
    mentions_cmd.add_argument("--platform", choices=["google", "chat_gpt", "chatgpt"], default=None,
                              help="AI platform filter (omit for both google and chat_gpt)")
    mentions_cmd.add_argument("--language-code", default="en")
    mentions_cmd.add_argument("--location-code", type=int, default=2840)
    mentions_cmd.add_argument("--location-name", default=None)
    mentions_cmd.add_argument("--item-limit", type=int, default=None, help="Maximum returned rows (1..1000)")
    mentions_cmd.add_argument("--offset", type=int, default=None, help="Result pagination offset")
    mentions_cmd.add_argument("--date-from", default=None, help="Start date YYYY-MM-DD (historical/timeseries)")
    mentions_cmd.add_argument("--date-to", default=None, help="End date YYYY-MM-DD (historical/timeseries)")
    mentions_cmd.add_argument("--group-range", choices=["day", "week", "month", "year"], default=None,
                              help="Timeseries delta/new-lost interval")
    mentions_cmd.add_argument("--links-scope", choices=["sources", "search_results"], default=None,
                              help="Link extraction scope for top-domains / top-pages endpoints")
    mentions_cmd.add_argument("--tag", default=None)
    _execution_flags(mentions_cmd)

    domain_tech_cmd = sub.add_parser("domain-tech", help="Preview a Domain Analytics Technologies lookup for a target domain")
    domain_tech_cmd.add_argument("target", help="Target domain name or URL")
    _execution_flags(domain_tech_cmd)

    content_cmd = sub.add_parser("content-analysis", help="Preview a Content Analysis citation/sentiment/trends task")
    content_cmd.add_argument("keyword", nargs="?", default=None,
                             help="Target keyword (omit when using --endpoint category-trends)")
    content_cmd.add_argument("--endpoint", choices=sorted(CONTENT_ANALYSIS_ENDPOINTS), default="summary",
                             help="Content Analysis endpoint lane (default: summary)")
    content_cmd.add_argument("--category-code", type=int, default=None,
                             help="Google category code (required for category-trends)")
    content_cmd.add_argument("--date-from", default=None, help="Start date YYYY-MM-DD (phrase-trends/category-trends)")
    content_cmd.add_argument("--date-to", default=None, help="End date YYYY-MM-DD (phrase-trends/category-trends)")
    content_cmd.add_argument("--date-group", choices=["day", "week", "month"], default=None,
                             help="Trend grouping interval (default: month)")
    content_cmd.add_argument("--item-limit", type=int, default=None, help="Maximum citations returned (search only)")
    content_cmd.add_argument("--tag", default=None)
    _execution_flags(content_cmd)

    view = sub.add_parser("view", help="Inspect saved JSON locally without another API request")
    view.add_argument("file", type=Path)
    _output_flags(view)
    wait = sub.add_parser("wait", help="Retrieve an existing task with bounded GET polling; never submits")
    wait.add_argument("path")
    wait.add_argument("--dry-run", action="store_true", help="Preview retrieval parameters offline (default without --execute)")
    wait.add_argument("--execute", action="store_true", help="Start bounded retrieval; otherwise preview")
    wait.add_argument("--attempts", type=int, default=5)
    wait.add_argument("--interval", type=float, default=5)
    wait.add_argument("--timeout", type=float, default=90)
    wait.add_argument("--max-elapsed", type=float, default=300)
    _output_flags(wait)
    docs = sub.add_parser("docs", help="Discover official documentation; no API credentials or charges")
    doc_commands = docs.add_subparsers(dest="docs_command", required=True)
    for name in ("index", "sections", "search", "read"):
        doc = doc_commands.add_parser(name)
        doc.add_argument("--cache-dir", type=Path)
        doc.add_argument("--offline", action="store_true", help="Use only cached documentation, even when stale")
        doc.add_argument("--refresh", action="store_true")
        doc.add_argument("--timeout", type=float, default=20)
        if name in ("index", "search"):
            doc.add_argument("--section")
        if name == "search":
            doc.add_argument("query")
            doc.add_argument("--limit", type=int, default=20)
        if name == "read":
            doc.add_argument("path")
    args = parser.parse_args(argv)
    try:
        validate_view(getattr(args, "select", None),
                      getattr(args, "limit", None) if args.command != "docs" else None)
        output = getattr(args, "output", None)
        # Reserve before credentials/HTTP so an existing file cannot cause a paid rerun.
        with ResponseFile(output) if output else nullcontext() as destination:
            try:
                result = _run(args)
            except ApiError as exc:
                if exc.response is not None:
                    _emit(exc.response, args, destination, error_response=True)
                raise
            return 0 if _emit(result, args, destination) else 2
    except (ApiError, CredentialError, ValueError, RecursionError, OSError) as exc:
        message = str(exc) if isinstance(exc, (ApiError, CredentialError, RouteError, DocumentationError)) else "Invalid input or local file error."
        error = {"error": type(exc).__name__, "message": message}
        if isinstance(exc, ApiError):
            error["request_may_have_completed"] = exc.request_may_have_completed
        if isinstance(exc, CostLimitError) and exc.details:
            error["details"] = exc.details
        print(json.dumps(error, allow_nan=False), file=sys.stderr)
        return 2


def _run(args):
    if args.command == "docs":
        options = dict(cache_dir=args.cache_dir, offline=args.offline,
                       refresh=args.refresh, timeout=args.timeout)
        if args.docs_command == "index":
            return docs_index(section=args.section, **options)
        if args.docs_command == "sections":
            return docs_sections(**options)
        if args.docs_command == "search":
            return docs_search(args.query, limit=args.limit, section=args.section, **options)
        return docs_read(args.path, **options)
    elif args.command == "view":
        target = _safe_local_path(args.file)
        if target.stat().st_size > MAX_RESPONSE_BYTES:
            raise ValueError("Input file exceeds maximum size limit.")
        return strict_json_loads(target.read_bytes())
    elif args.command == "wait":
        if getattr(args, "dry_run", False) and args.execute:
            raise RouteError("--dry-run and --execute cannot be combined.")
        path = retrieval_path(args.path)
        if not args.execute:
            return {"preview": True, "path": path, "method": "GET", "max_attempts": args.attempts,
                    "interval": args.interval, "timeout": args.timeout, "max_elapsed": args.max_elapsed}
        return wait_task(path, max_attempts=args.attempts, interval=args.interval,
                         timeout=args.timeout, max_elapsed=args.max_elapsed, consumer="cli")
    elif args.command == "routes":
        result = load_routes()
    elif args.command == "route":
        result = route_for(args.operation)
    elif args.command == "estimate":
        result = estimate_cost(args.operation, tasks=args.tasks, depth=args.depth, items=args.items,
                               keyword=args.keyword)
    elif args.command == "doctor":
        from .truth_gate import load_firecrawl_api_key

        creds = credential_status()
        login_set = bool(
            os.environ.get("DATAFORSEO_LOGIN")
            or os.environ.get("DATAFORSEO_USERNAME")
            or creds.get("present")
        )
        password_set = bool(
            os.environ.get("DATAFORSEO_PASSWORD")
            or creds.get("present")
        )
        result = {
            "status": "ok",
            "python": sys.version.split()[0],
            "version": __version__,
            "routes": len(load_routes()["routes"]),
            "credentials": creds,
            "dataforseo_login_configured": login_set,
            "dataforseo_password_configured": password_set,
            "firecrawl_api_key_configured": load_firecrawl_api_key() is not None,
            "live": False,
        }
        if args.live:
            response = api_request("/appendix/user_data")
            statuses = [t.get("status_code") for t in response.get("tasks") or []]
            if not statuses or any(s != 20000 for s in statuses):
                raise ApiError("Live authentication probe did not succeed.")
            result.update(live=True, status_code=response["status_code"], cost=response.get("cost"))
    else:
        if getattr(args, "dry_run", False) and getattr(args, "execute", False):
            raise RouteError("--dry-run and --execute cannot be combined.")
        route_name: str | None = None
        if args.command == "call":
            path = normalize_path(args.path)
            if args.body_file:
                body_target = _safe_local_path(args.body_file)
                if body_target.stat().st_size > 10 * 1024 * 1024:
                    raise ValueError("Task body file exceeds maximum size limit.")
                payload = strict_json_loads(body_target.read_bytes())
            else:
                payload = None
            method = args.method or ("POST" if payload is not None else "GET")
        elif args.command == "ai-mode":
            route_name, task = _build_ai_mode_task(
                args.keyword,
                location_code=args.location_code,
                location_name=args.location_name,
                location_coordinate=args.location_coordinate,
                language_code=args.language_code,
                device=args.device,
                os=args.os,
                mode=args.mode,
                expand_citations=True if args.expand_citations else None,
                calculate_rectangles=True if args.calculate_rectangles else None,
                tag=args.tag,
            )
            path, payload, method = route_for(route_name)["path"], [task], "POST"
        elif args.command == "llm-scraper":
            route_name, task = _build_llm_scraper_task(
                args.keyword,
                provider=args.provider,
                mode=args.mode,
                location_code=args.location_code,
                location_name=args.location_name,
                location_coordinate=args.location_coordinate,
                language_code=args.language_code,
                force_web_search=True if args.force_web_search else None,
                expand_citations=True if args.expand_citations else None,
                tag=args.tag,
            )
            path, payload, method = route_for(route_name)["path"], [task], "POST"
        elif args.command == "llm-responses":
            route_name, task = _build_llm_responses_task(
                args.prompt,
                provider=args.provider,
                model_name=args.model_name,
                max_output_tokens=args.max_output_tokens,
                temperature=args.temperature,
                top_p=args.top_p,
                web_search=True if args.web_search else None,
                force_web_search=True if args.force_web_search else None,
                web_search_country_iso_code=args.web_search_country,
                web_search_city=args.web_search_city,
                use_reasoning=True if args.use_reasoning else None,
                system_message=args.system_message,
                tag=args.tag,
            )
            path, payload, method = route_for(route_name)["path"], [task], "POST"
        elif args.command == "llm-mentions":
            route_name, task = _build_llm_mentions_task(
                args.targets,
                endpoint=args.endpoint,
                target_type=args.target_type,
                platform=args.platform,
                location_code=args.location_code,
                location_name=args.location_name,
                language_code=args.language_code,
                limit=args.item_limit,
                offset=args.offset,
                date_from=args.date_from,
                date_to=args.date_to,
                group_range=args.group_range,
                links_scope=args.links_scope,
                tag=args.tag,
            )
            path, payload, method = route_for(route_name)["path"], [task], "POST"
        elif args.command == "domain-tech":
            route_name, task = _build_domain_technologies_task(args.target)
            path, payload, method = route_for(route_name)["path"], [task], "POST"
        elif args.command == "content-analysis":
            route_name, task = _build_content_analysis_task(
                args.keyword,
                endpoint=args.endpoint,
                category_code=args.category_code,
                date_from=args.date_from,
                date_to=args.date_to,
                date_group=args.date_group,
                limit=args.item_limit,
                tag=args.tag,
            )
            path, payload, method = route_for(route_name)["path"], [task], "POST"
        else:
            route_name = args.command
            path = route_for(args.command)["path"]
            task = {"language_code": args.language_code}
            if args.command == "demand":
                task.update(keywords=args.keywords, location_code=args.location_code)
            elif args.command == "competitors":
                if not 1 <= args.item_limit <= 1000:
                    raise RouteError("--item-limit must be between 1 and 1000.")
                task.update(keywords=args.keywords, location_code=args.location_code, limit=args.item_limit)
            elif args.command in ("ranked-keywords", "relevant-pages"):
                if not 1 <= args.item_limit <= 1000:
                    raise RouteError("--item-limit must be between 1 and 1000.")
                from .client import _normalize_target_domain
                task.update(target=_normalize_target_domain(args.keywords[0]),
                            location_code=args.location_code, limit=args.item_limit)
            elif args.command == "business":
                task.update(keyword=args.keywords[0])
                if getattr(args, "location_name", None):
                    task["location_name"] = args.location_name
                else:
                    task["location_code"] = args.location_code
            else:
                max_depth = 700 if args.command == "maps" else 200
                if not 1 <= args.depth <= max_depth:
                    raise RouteError(f"--depth must be between 1 and {max_depth}.")
                task.update(keyword=args.keywords[0], depth=args.depth)
                if args.command == "maps":
                    task["location_coordinate"] = args.location_coordinate
                elif getattr(args, "location_name", None):
                    task["location_name"] = args.location_name
                else:
                    task["location_code"] = args.location_code
                if getattr(args, "device", None):
                    task["device"] = args.device
                if getattr(args, "os", None):
                    task["os"] = args.os
                if args.command == "serp":
                    _country = getattr(args, "country", "US")
                    if not isinstance(_country, str) or not re.fullmatch(r"[A-Za-z]{2}", _country):
                        raise RouteError("--country must be a 2-letter ASCII ISO code (e.g. US).")
                    if getattr(args, "bulk_research", False):
                        task["resolve_poisoned_results"] = False
                    elif getattr(args, "no_resolve_poisoned", False):
                        if not allow_poisoned():
                            raise RouteError("--no-resolve-poisoned is refused: decoy defense is mandatory. Set "
                                             "LEGENDS_DFS_ALLOW_POISONED=1 for an unprotected pull.")
                        task["resolve_poisoned_results"] = False
                    else:
                        task["resolve_poisoned_results"] = resolve_poisoned_default()
                    goto = getattr(args, "resolve_goto_urls", None)
                    if goto is None:
                        goto = (not getattr(args, "bulk_research", False)) and (args.depth <= 10)
                    if goto:
                        task["resolve_goto_urls"] = True
            payload, method = [task], "POST"
        if not args.execute:
            standard_path = path.removesuffix(".ai")
            bulk_mode = bool(getattr(args, "bulk_research", False))
            preview_body = payload
            if (
                method == "POST"
                and _is_organic_serp_request_path(standard_path)
                and isinstance(payload, list)
                and payload
                and all(isinstance(t, dict) for t in payload)
            ):
                preview_body, _ = _enforce_resolve(payload, bulk_research=bulk_mode)
            result = {"preview": True, "path": path, "method": method, "body": preview_body,
                      "estimated_cost_usd": args.estimated_cost_usd, "max_cost_usd": args.max_cost_usd}
            if method == "POST" and _is_organic_serp_request_path(standard_path):
                result["caller_class"] = "bulk_research" if bulk_mode else "client_dossier"
            if route_name is not None:
                result["route"] = route_name
                if (
                    method == "POST"
                    and _is_organic_serp_request_path(standard_path)
                    and isinstance(preview_body, list)
                    and preview_body
                    and all(isinstance(t, dict) for t in preview_body)
                ):
                    floor_usd, _ = _organic_serp_operator_floor(standard_path, preview_body)
                    result["baseline_cost_usd"] = floor_usd
                else:
                    first_task = (
                        preview_body[0]
                        if isinstance(preview_body, list) and preview_body and isinstance(preview_body[0], dict)
                        else {}
                    )
                    est_depth = int(first_task.get("depth") or 0)
                    raw_limit = first_task.get("limit")
                    if raw_limit is not None:
                        est_items = int(raw_limit or 0)
                    elif route_name in _INPUT_ITEM_FIELDS_BY_ROUTE:
                        seq = first_task.get(_INPUT_ITEM_FIELDS_BY_ROUTE[route_name])
                        est_items = len(seq) if isinstance(seq, list) else 0
                    else:
                        est_items = 0
                    est = estimate_cost(route_name, tasks=1, depth=est_depth, items=est_items)
                    if est["estimated_cost_usd"] is not None:
                        result["baseline_cost_usd"] = est["estimated_cost_usd"]
            if args.command == "serp":
                result["truth_gate"] = {
                    "consensus_provider": getattr(args, "consensus_provider", "firecrawl"),
                    "country": getattr(args, "country", "US"),
                    "local_maps_check": getattr(args, "local_maps_check", False),
                }
            if (
                method == "POST"
                and (_is_organic_serp_request_path(standard_path) or _is_web_mode_serp_request_path(standard_path))
                and isinstance(preview_body, list)
                and any(isinstance(t, dict) and _task_has_operator(t) for t in preview_body)
            ):
                if _is_organic_serp_request_path(standard_path):
                    floor_usd, op_mult = _organic_serp_operator_floor(standard_path, preview_body)
                else:
                    floor_usd, op_mult = _web_mode_serp_operator_floor(standard_path, preview_body)
                result["operator_cost_multiplier"] = op_mult
                result["operator_baseline_cost_usd"] = floor_usd
                result["warning"] = (
                    "Keyword contains a Google search operator that triggers DataForSEO's 5x SERP task surcharge."
                )
        else:
            if method == "POST" and (args.estimated_cost_usd is None or args.max_cost_usd is None):
                raise RouteError("Paid CLI execution requires --estimated-cost-usd and --max-cost-usd.")
            if args.command == "serp":
                serp_kwargs = dict(
                    location_code=args.location_code,
                    location_name=getattr(args, "location_name", None),
                    language_code=args.language_code,
                    depth=args.depth,
                    device=getattr(args, "device", None),
                    os=getattr(args, "os", None),
                    max_poison_retries=getattr(args, "max_poison_retries", 2),
                    labs_fallback=getattr(args, "labs_fallback", False),
                    resolve_poisoned_results=False if getattr(args, "no_resolve_poisoned", False) else None,
                    allow_unverified=getattr(args, "allow_unverified", False),
                    resolve_goto_urls=getattr(args, "resolve_goto_urls", None),
                    verify_no_swap=getattr(args, "verify_no_swap", False),
                    consensus_provider=getattr(args, "consensus_provider", "firecrawl"),
                    country=getattr(args, "country", "US"),
                    local_maps_check=getattr(args, "local_maps_check", False),
                    confirm=True,
                    timeout=args.timeout,
                    consumer="cli",
                    estimated_cost_usd=args.estimated_cost_usd,
                    max_cost_usd=args.max_cost_usd,
                )
                if getattr(args, "bulk_research", False):
                    serp_kwargs["bulk_research"] = True
                result = serp(args.keywords[0], **serp_kwargs)
            else:
                req_kwargs = dict(
                    method=method, confirm=True, timeout=args.timeout,
                    consumer="cli", estimated_cost_usd=args.estimated_cost_usd,
                    max_cost_usd=args.max_cost_usd,
                )
                if getattr(args, "bulk_research", False):
                    req_kwargs["bulk_research"] = True
                result = api_request(path, payload, **req_kwargs)
    return result


def _emit(result, args, destination, *, error_response=False):
    if destination:
        try:
            destination.write(result)
        except (OSError, ValueError):
            print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
            print(json.dumps({"error": "OutputError", "message":
                  "Response received but saving failed. Full response printed to stdout; do not repeat the request."},
                  allow_nan=False),
                  file=sys.stderr)
            return False
    limit = getattr(args, "limit", None) if args.command != "docs" else None
    print(json.dumps(response_view(result, summary=getattr(args, "summary", False) or error_response,
                     select=getattr(args, "select", None), limit=limit,
                     output_file=str(destination.target) if destination else None),
                     indent=2, ensure_ascii=False, allow_nan=False))
    return True
