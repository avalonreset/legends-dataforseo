"""0.2.0 hermetic unit tests: AI/LLM SERP routes, LLM Mentions _lite, Domain Analytics, Content Analysis, and spend guards."""

from __future__ import annotations

import io
import json

import pytest

from legends_dataforseo import (
    AI_TIMEOUT_S,
    CONTENT_ANALYSIS_ENDPOINTS,
    CostLimitError,
    Credentials,
    LLM_MENTIONS_ENDPOINTS,
    LLM_RESPONSE_PROVIDERS,
    LLM_SCRAPER_PROVIDERS,
    RouteError,
    SERP_OPERATOR_COST_MULTIPLIER,
    SERP_TIMEOUT_S,
    ai_mode,
    api_request,
    cli,
    competitors,
    content_analysis,
    domain_technologies,
    estimate_cost,
    llm_mentions,
    llm_responses,
    llm_scraper,
    load_routes,
    ranked_keywords,
    relevant_pages,
    route_for,
)
from legends_dataforseo import client, tasks


V020_ROUTES = {
    # Google AI Mode
    "ai-mode-html": ("serp", "POST", "/serp/google/ai_mode/live/html", "live", 0.004),
    "ai-mode-task-post": ("serp", "POST", "/serp/google/ai_mode/task_post", "standard_queue", 0.0012),
    "ai-mode-task-get": ("serp", "GET", "/serp/google/ai_mode/task_get/advanced/{id}", "free", 0.0),
    "ai-mode-task-get-html": ("serp", "GET", "/serp/google/ai_mode/task_get/html/{id}", "free", 0.0),
    # ChatGPT & Gemini LLM Scrapers
    "llm-scraper-chatgpt": ("ai_optimization", "POST", "/ai_optimization/chat_gpt/llm_scraper/live/advanced", "live", 0.004),
    "llm-scraper-chatgpt-html": ("ai_optimization", "POST", "/ai_optimization/chat_gpt/llm_scraper/live/html", "live", 0.004),
    "llm-scraper-chatgpt-task-post": ("ai_optimization", "POST", "/ai_optimization/chat_gpt/llm_scraper/task_post", "standard_queue", 0.0012),
    "llm-scraper-chatgpt-task-get": ("ai_optimization", "GET", "/ai_optimization/chat_gpt/llm_scraper/task_get/advanced/{id}", "free", 0.0),
    "llm-scraper-chatgpt-task-get-html": ("ai_optimization", "GET", "/ai_optimization/chat_gpt/llm_scraper/task_get/html/{id}", "free", 0.0),
    "llm-scraper-gemini": ("ai_optimization", "POST", "/ai_optimization/gemini/llm_scraper/live/advanced", "live", 0.004),
    "llm-scraper-gemini-html": ("ai_optimization", "POST", "/ai_optimization/gemini/llm_scraper/live/html", "live", 0.004),
    "llm-scraper-gemini-task-post": ("ai_optimization", "POST", "/ai_optimization/gemini/llm_scraper/task_post", "standard_queue", 0.0012),
    "llm-scraper-gemini-task-get": ("ai_optimization", "GET", "/ai_optimization/gemini/llm_scraper/task_get/advanced/{id}", "free", 0.0),
    "llm-scraper-gemini-task-get-html": ("ai_optimization", "GET", "/ai_optimization/gemini/llm_scraper/task_get/html/{id}", "free", 0.0),
    # LLM Responses Standard Queue & Models
    "llm-responses-chatgpt-task-post": ("ai_optimization", "POST", "/ai_optimization/chat_gpt/llm_responses/task_post", "standard_queue", 0.0102),
    "llm-responses-chatgpt-task-get": ("ai_optimization", "GET", "/ai_optimization/chat_gpt/llm_responses/task_get/{id}", "free", 0.0),
    "llm-responses-claude-task-post": ("ai_optimization", "POST", "/ai_optimization/claude/llm_responses/task_post", "standard_queue", 0.0102),
    "llm-responses-claude-task-get": ("ai_optimization", "GET", "/ai_optimization/claude/llm_responses/task_get/{id}", "free", 0.0),
    "llm-responses-gemini-task-post": ("ai_optimization", "POST", "/ai_optimization/gemini/llm_responses/task_post", "standard_queue", 0.0102),
    "llm-responses-gemini-task-get": ("ai_optimization", "GET", "/ai_optimization/gemini/llm_responses/task_get/{id}", "free", 0.0),
    "llm-models-chatgpt": ("ai_optimization", "GET", "/ai_optimization/chat_gpt/llm_responses/models", "free", 0.0),
    "llm-models-claude": ("ai_optimization", "GET", "/ai_optimization/claude/llm_responses/models", "free", 0.0),
    "llm-models-gemini": ("ai_optimization", "GET", "/ai_optimization/gemini/llm_responses/models", "free", 0.0),
    "llm-models-perplexity": ("ai_optimization", "GET", "/ai_optimization/perplexity/llm_responses/models", "free", 0.0),
    # LLM Mentions Expansion & _lite (identical $0.10/task + $0.001/row pricing)
    "llm-mentions-target-metrics-lite": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/target_metrics_lite/live", "live", 0.1),
    "llm-mentions-multi-target": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/multi_target_metrics/live", "live", 0.1),
    "llm-mentions-top-domains-lite": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/top_mentioned_domains_lite/live", "live", 0.1),
    "llm-mentions-top-pages-lite": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/top_mentioned_pages_lite/live", "live", 0.1),
    "llm-mentions-top-brands": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/top_mentioned_brands/live", "live", 0.1),
    "llm-mentions-top-brands-lite": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/top_mentioned_brands_lite/live", "live", 0.1),
    "llm-mentions-top-brand-categories": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/top_mentioned_brand_categories/live", "live", 0.1),
    "llm-mentions-top-brand-categories-lite": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/top_mentioned_brand_categories_lite/live", "live", 0.1),
    "llm-mentions-historical": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/historical/live", "live", 0.1),
    "llm-mentions-timeseries-delta": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/timeseries_delta/live", "live", 0.1),
    "llm-mentions-timeseries-new-lost": ("ai_optimization", "POST", "/ai_optimization/llm_mentions/timeseries_new_lost/live", "live", 0.1),
    # Domain Analytics
    "domain-technologies": ("domain_analytics", "POST", "/domain_analytics/technologies/domain_technologies/live", "live", 0.012),
    "domains-by-technology": ("domain_analytics", "POST", "/domain_analytics/technologies/domains_by_technology/live", "live", 0.012),
    "domains-by-html-terms": ("domain_analytics", "POST", "/domain_analytics/technologies/domains_by_html_terms/live", "live", 0.012),
    "aggregation-technologies": ("domain_analytics", "POST", "/domain_analytics/technologies/aggregation_technologies/live", "live", 0.012),
    "technologies-summary": ("domain_analytics", "POST", "/domain_analytics/technologies/technologies_summary/live", "live", 0.012),
    "technology-stats": ("domain_analytics", "POST", "/domain_analytics/technologies/technology_stats/live", "live", 0.012),
    "whois-overview": ("domain_analytics", "POST", "/domain_analytics/whois/overview/live", "live", 0.12),
    # Content Analysis
    "content-search": ("content_analysis", "POST", "/content_analysis/search/live", "live", 0.024),
    "content-summary": ("content_analysis", "POST", "/content_analysis/summary/live", "live", 0.024),
    "content-sentiment": ("content_analysis", "POST", "/content_analysis/sentiment_analysis/live", "live", 0.024),
    "content-rating-distribution": ("content_analysis", "POST", "/content_analysis/rating_distribution/live", "live", 0.024),
    "content-phrase-trends": ("content_analysis", "POST", "/content_analysis/phrase_trends/live", "live", 0.024),
    "content-category-trends": ("content_analysis", "POST", "/content_analysis/category_trends/live", "live", 0.024),
}


def _mock_transport(monkeypatch):
    sent = []

    def fake_open(request, timeout):
        sent.append((request.full_url, request.get_method(), json.loads(request.data.decode("utf-8")) if request.data else None, timeout))
        return io.BytesIO(json.dumps({"status_code": 20000, "cost": 0.004, "tasks": [{"id": "t-1", "status_code": 20000, "result": []}]}).encode("utf-8"))

    monkeypatch.setattr(client, "_open", fake_open)
    return sent


def test_v020_route_catalog_entries_aliases_and_wait_support():
    assert len(V020_ROUTES) == 48
    catalog = load_routes()
    assert catalog["version"] == "0.2.0"
    assert len(catalog["routes"]) == 101
    for name, (section, method, path, mode, usd) in V020_ROUTES.items():
        route = route_for(name)
        assert (route["section"], route["method"], route["path"], route["mode"]) == (section, method, path, mode)
        assert estimate_cost(name)["estimated_cost_usd"] == usd, name
        if method == "GET" and not route["charged"]:
            concrete = path.replace("{id}", "abc-123")
            assert client._known_free_get(concrete), name
            if "/task_get/" in path:
                assert tasks.retrieval_path(concrete) == concrete
    # Aliases resolve cleanly
    assert route_for("chatgpt-scraper")["name"] == "llm-scraper-chatgpt"
    assert route_for("gemini-scraper-html")["name"] == "llm-scraper-gemini-html"
    assert route_for("llm-mentions-aggregated-lite")["name"] == "llm-mentions-target-metrics-lite"
    assert route_for("domain-tech")["name"] == "domain-technologies"
    assert route_for("domain-whois")["name"] == "whois-overview"
    assert route_for("content-analysis-sentiment")["name"] == "content-sentiment"


def test_ai_timeout_and_single_task_guards(monkeypatch):
    sent = _mock_transport(monkeypatch)
    creds = Credentials("u", "p")
    # Default AI Optimization timeout is 180 s (AI_TIMEOUT_S)
    llm_scraper("best python frameworks", provider="chatgpt", confirm=True, credentials=creds,
                estimated_cost_usd=0.004, max_cost_usd=0.01)
    assert sent[0][0].endswith("/ai_optimization/chat_gpt/llm_scraper/live/advanced")
    assert sent[0][3] == AI_TIMEOUT_S == 180.0
    # Default SERP AI Mode timeout is 300 s (SERP_TIMEOUT_S)
    ai_mode("best python frameworks", mode="html", expand_citations=True, confirm=True, credentials=creds,
            estimated_cost_usd=0.004, max_cost_usd=0.01)
    assert sent[1][0].endswith("/serp/google/ai_mode/live/html")
    assert sent[1][2] == [{"keyword": "best python frameworks", "language_code": "en", "location_code": 2840, "expand_citations": True}]
    assert sent[1][3] == SERP_TIMEOUT_S == 300.0
    # Live AI Optimization endpoints enforce 1 task per call
    with pytest.raises(RouteError, match="one task per call"):
        api_request(
            "/ai_optimization/chat_gpt/llm_scraper/live/advanced",
            [{"keyword": "a", "location_code": 2840, "language_code": "en"},
             {"keyword": "b", "location_code": 2840, "language_code": "en"}],
            confirm=True, credentials=creds,
        )
    with pytest.raises(RouteError, match="one task per call"):
        api_request(
            "/ai_optimization/llm_mentions/target_metrics_lite/live",
            [{"target": [{"keyword": "a"}]}, {"target": [{"keyword": "b"}]}],
            confirm=True, credentials=creds,
        )
    # Standard queue AI Optimization rejects > 100 tasks
    with pytest.raises(RouteError, match="at most 100"):
        api_request(
            "/ai_optimization/gemini/llm_scraper/task_post",
            [{"keyword": f"k{i}"} for i in range(101)],
            confirm=True, credentials=creds,
        )


def test_ai_mode_validation_and_cli_preview(capsys):
    assert cli.main(["ai-mode", "technical seo", "--mode", "html", "--expand-citations", "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["preview"] is True
    assert preview["route"] == "ai-mode-html"
    assert preview["path"] == "/serp/google/ai_mode/live/html"
    assert preview["baseline_cost_usd"] == 0.004
    assert preview["body"] == [{"keyword": "technical seo", "language_code": "en", "location_code": 2840, "expand_citations": True}]

    # Incompatible mode options fail closed offline
    with pytest.raises(RouteError, match="expand_citations"):
        ai_mode("seo", mode="advanced", expand_citations=True)
    with pytest.raises(RouteError, match="calculate_rectangles"):
        ai_mode("seo", mode="html", calculate_rectangles=True)
    with pytest.raises(RouteError, match="700 characters"):
        ai_mode("x" * 701)
    with pytest.raises(ValueError, match="location_code"):
        ai_mode("seo", location_code=True)
    # --dry-run and --execute cannot be combined
    assert cli.main(["ai-mode", "seo", "--dry-run", "--execute", "--estimated-cost-usd", "0.01", "--max-cost-usd", "0.01"]) == 2
    assert "cannot be combined" in capsys.readouterr().err


def test_llm_scraper_validation_and_cli_previews(capsys, monkeypatch):
    assert LLM_SCRAPER_PROVIDERS == ("chatgpt", "gemini")
    # ChatGPT advanced with force_web_search
    assert cli.main(["llm-scraper", "best crm", "--provider", "chatgpt", "--force-web-search", "--dry-run"]) == 0
    cg = json.loads(capsys.readouterr().out)
    assert cg["path"] == "/ai_optimization/chat_gpt/llm_scraper/live/advanced"
    assert cg["baseline_cost_usd"] == 0.004
    assert cg["body"] == [{"keyword": "best crm", "language_code": "en", "location_code": 2840, "force_web_search": True}]

    # Gemini HTML with location_coordinate and expand_citations
    assert cli.main([
        "llm-scraper", "best crm", "--provider", "gemini", "--mode", "html",
        "--location-coordinate", "40.7128,-74.0060", "--expand-citations",
    ]) == 0
    gm = json.loads(capsys.readouterr().out)
    assert gm["path"] == "/ai_optimization/gemini/llm_scraper/live/html"
    assert gm["body"] == [{"keyword": "best crm", "language_code": "en",
                           "location_coordinate": "40.7128,-74.0060", "expand_citations": True}]

    # Provider/mode mismatches rejected before HTTP
    with pytest.raises(RouteError, match="force_web_search"):
        llm_scraper("crm", provider="gemini", force_web_search=True)
    with pytest.raises(RouteError, match="location_coordinate"):
        llm_scraper("crm", provider="chatgpt", location_coordinate="40.7,-74.0")
    with pytest.raises(RouteError, match="expand_citations"):
        llm_scraper("crm", provider="chatgpt", mode="advanced", expand_citations=True)
    with pytest.raises(RouteError, match="2000 characters"):
        llm_scraper("a" * 2001, provider="chatgpt")

    # Paid CLI requires cost flags and honors max_cost_usd
    assert cli.main(["llm-scraper", "best crm", "--execute"]) == 2
    assert "--max-cost-usd" in capsys.readouterr().err
    assert cli.main(["llm-scraper", "best crm", "--execute", "--estimated-cost-usd", "0.05", "--max-cost-usd", "0.01"]) == 2
    assert "CostLimitError" in capsys.readouterr().err

    # Mocked CLI execute hits exact endpoint
    sent = _mock_transport(monkeypatch)
    monkeypatch.setenv("DATAFORSEO_LOGIN", "u")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "p")
    assert cli.main([
        "llm-scraper", "best crm", "--provider", "gemini",
        "--execute", "--estimated-cost-usd", "0.004", "--max-cost-usd", "0.01",
    ]) == 0
    capsys.readouterr()
    assert sent[0][0].endswith("/ai_optimization/gemini/llm_scraper/live/advanced")
    assert sent[0][3] == AI_TIMEOUT_S


def test_llm_responses_validation_and_cli_preview(capsys, monkeypatch):
    assert LLM_RESPONSE_PROVIDERS == ("chatgpt", "claude", "gemini", "perplexity")
    assert cli.main([
        "llm-responses", "Top SEO tools", "--provider", "claude",
        "--model-name", "claude-sonnet-4-5", "--use-reasoning", "--web-search",
        "--web-search-country", "us", "--dry-run",
    ]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["path"] == "/ai_optimization/claude/llm_responses/live"
    assert preview["baseline_cost_usd"] == 0.03
    assert preview["body"] == [{
        "user_prompt": "Top SEO tools",
        "model_name": "claude-sonnet-4-5",
        "web_search": True,
        "web_search_country_iso_code": "US",
        "use_reasoning": True,
    }]

    # Provider-specific guards
    with pytest.raises(RouteError, match="perplexity"):
        llm_responses("hi", provider="perplexity", model_name="sonar", web_search=True)
    with pytest.raises(RouteError, match="force_web_search"):
        llm_responses("hi", provider="gemini", model_name="gemini-2.5-flash", force_web_search=True)
    with pytest.raises(RouteError, match="web_search_country_iso_code"):
        llm_responses("hi", provider="gemini", model_name="gemini-2.5-flash", web_search_country_iso_code="US")
    with pytest.raises(RouteError, match="use_reasoning"):
        llm_responses("hi", provider="chatgpt", model_name="gpt-4o-mini", use_reasoning=True)
    with pytest.raises(RouteError, match="2-letter"):
        llm_responses("hi", provider="chatgpt", model_name="gpt-4o-mini", web_search_country_iso_code="USA")
    with pytest.raises(ValueError, match="temperature"):
        llm_responses("hi", provider="chatgpt", model_name="gpt-4o-mini", temperature=2.5)

    # Free models GET route needs no confirm=True
    sent = _mock_transport(monkeypatch)
    api_request("/ai_optimization/gemini/llm_responses/models", credentials=Credentials("u", "p"))
    assert sent[0][1] == "GET"
    assert sent[0][0].endswith("/ai_optimization/gemini/llm_responses/models")


def test_llm_mentions_all_15_endpoints_and_guards(capsys, monkeypatch):
    assert len(LLM_MENTIONS_ENDPOINTS) == 15
    sent = _mock_transport(monkeypatch)
    creds = Credentials("u", "p")

    for ep in LLM_MENTIONS_ENDPOINTS:
        kwargs = {"endpoint": ep, "confirm": True, "credentials": creds,
                  "estimated_cost_usd": 0.1, "max_cost_usd": 0.1}
        if ep in ("timeseries-delta", "timeseries-new-lost"):
            kwargs.update(date_from="2026-01-01", date_to="2026-06-01", group_range="month")
        target = {"cg": "chatgpt", "cl": "claude"} if ep == "multi-target" else "technical seo"
        llm_mentions(target, **kwargs)
    assert len(sent) == 15

    # CLI previews: default target-metrics-lite, multi-target, timeseries-delta, domain normalization
    assert cli.main(["llm-mentions", "https://www.Example.com/about", "--target-type", "domain", "--platform", "chat_gpt", "--dry-run"]) == 0
    lite = json.loads(capsys.readouterr().out)
    assert lite["path"] == "/ai_optimization/llm_mentions/target_metrics_lite/live"
    assert lite["baseline_cost_usd"] == 0.1
    assert lite["body"] == [{
        "language_code": "en",
        "location_code": 2840,
        "platform": "chat_gpt",
        "target": [{"domain": "example.com"}],
    }]

    assert cli.main(["llm-mentions", "ChatGPT", "Claude AI", "--endpoint", "multi-target", "--dry-run"]) == 0
    mt = json.loads(capsys.readouterr().out)
    assert mt["path"] == "/ai_optimization/llm_mentions/multi_target_metrics/live"
    assert mt["body"][0]["targets"] == [
        {"key": "chatgpt", "target": [{"keyword": "ChatGPT"}]},
        {"key": "claude_ai", "target": [{"keyword": "Claude AI"}]},
    ]

    assert cli.main([
        "llm-mentions", "example.com", "--target-type", "domain",
        "--endpoint", "timeseries-delta", "--date-from", "2026-01-01",
        "--date-to", "2026-06-01", "--group-range", "month",
    ]) == 0
    ts = json.loads(capsys.readouterr().out)
    assert ts["path"] == "/ai_optimization/llm_mentions/timeseries_delta/live"
    assert ts["body"][0]["group_range"] == "month"

    # Validation guards
    with pytest.raises(RouteError, match="requires date_from"):
        llm_mentions("seo", endpoint="timeseries-delta")
    with pytest.raises(RouteError, match="valid calendar date"):
        llm_mentions("seo", endpoint="timeseries-new-lost", date_from="2026-02-31", date_to="2026-03-01", group_range="day")
    with pytest.raises(RouteError, match="on or before"):
        llm_mentions("seo", endpoint="timeseries-delta", date_from="2026-06-01", date_to="2026-01-01", group_range="month")
    with pytest.raises(RouteError, match="links_scope"):
        llm_mentions("seo", endpoint="top-brands-lite", links_scope="sources")
    with pytest.raises(RouteError, match="http\\(s\\)"):
        llm_mentions("javascript:alert(1)", target_type="url")
    with pytest.raises(CostLimitError):
        llm_mentions("seo", endpoint="target-metrics-lite", confirm=False)


def test_domain_tech_content_analysis_and_labs_word_count_filters(capsys, monkeypatch):
    assert len(CONTENT_ANALYSIS_ENDPOINTS) == 6
    # Domain tech preview + normalization
    assert cli.main(["domain-tech", "https://www.Example.org/pricing", "--dry-run"]) == 0
    dt = json.loads(capsys.readouterr().out)
    assert dt["path"] == "/domain_analytics/technologies/domain_technologies/live"
    assert dt["baseline_cost_usd"] == 0.012
    assert dt["body"] == [{"target": "example.org"}]

    # Content analysis previews (sentiment, phrase-trends, category-trends)
    assert cli.main(["content-analysis", "technical seo", "--endpoint", "sentiment", "--dry-run"]) == 0
    ca = json.loads(capsys.readouterr().out)
    assert ca["path"] == "/content_analysis/sentiment_analysis/live"
    assert ca["baseline_cost_usd"] == 0.024
    assert ca["body"] == [{"keyword": "technical seo"}]

    assert cli.main(["content-analysis", "--endpoint", "category-trends", "--category-code", "10001", "--date-from", "2026-01-01"]) == 0
    ct = json.loads(capsys.readouterr().out)
    assert ct["path"] == "/content_analysis/category_trends/live"
    assert ct["body"] == [{"category_code": 10001, "date_from": "2026-01-01"}]

    with pytest.raises(RouteError, match="category_code"):
        content_analysis(endpoint="category-trends", date_from="2026-01-01")
    with pytest.raises(RouteError, match="keyword is not accepted"):
        content_analysis("seo", endpoint="category-trends", category_code=10001, date_from="2026-01-01")
    with pytest.raises(RouteError, match="date_from"):
        content_analysis("seo", endpoint="phrase-trends")
    with pytest.raises(RouteError, match="limit is only supported"):
        content_analysis("seo", endpoint="summary", limit=10)

    # Labs word-count / numeric filters & domain_technologies execution
    sent = _mock_transport(monkeypatch)
    creds = Credentials("u", "p")
    domain_technologies("example.com", confirm=True, credentials=creds, estimated_cost_usd=0.01, max_cost_usd=0.02)
    competitors(["seo"], filters=["keywords_count", ">=", 5], confirm=True, credentials=creds, estimated_cost_usd=0.02, max_cost_usd=0.05)
    ranked_keywords("example.com", filters=["keyword_data.keyword_properties.words_count", ">=", 3],
                    confirm=True, credentials=creds, estimated_cost_usd=0.02, max_cost_usd=0.05)
    relevant_pages("example.com", filters=["metrics.organic.count", ">=", 10],
                   confirm=True, credentials=creds, estimated_cost_usd=0.02, max_cost_usd=0.05)
    assert sent[0][2] == [{"target": "example.com"}]
    assert sent[1][2][0]["filters"] == ["keywords_count", ">=", 5]
    assert sent[2][2][0]["filters"] == ["keyword_data.keyword_properties.words_count", ">=", 3]
    assert sent[3][2][0]["filters"] == ["metrics.organic.count", ">=", 10]
    with pytest.raises(RouteError, match="nonempty list"):
        competitors(["seo"], filters=[], confirm=True, credentials=creds)


def test_existing_serp_guards_and_truth_gate_preview_preserved(capsys):
    assert SERP_OPERATOR_COST_MULTIPLIER == 5
    # Normal organic SERP preview includes mandatory resolve ($0.004 baseline) and truth_gate block
    assert cli.main(["serp", "technical seo", "--dry-run"]) == 0
    normal = json.loads(capsys.readouterr().out)
    assert normal["baseline_cost_usd"] == 0.004
    assert normal["body"][0]["resolve_poisoned_results"] is True
    assert normal["body"][0]["resolve_goto_urls"] is True
    assert normal["truth_gate"]["consensus_provider"] == "firecrawl"

    # 5x operator preview floors baseline_cost_usd and operator_baseline_cost_usd identically
    assert cli.main(["serp", "site:reddit.com technical seo"]) == 0
    op = json.loads(capsys.readouterr().out)
    assert op["operator_cost_multiplier"] == 5
    assert op["operator_baseline_cost_usd"] == 0.02
    assert op["baseline_cost_usd"] == 0.02


def test_pricing_calibration_across_llm_mentions_domain_tech_and_content_analysis():
    from pathlib import Path

    # All 15 llm-mentions routes (including every _lite route) carry $0.10/task + $0.001/row.
    llm_routes = [r for r in load_routes()["routes"] if r["family"] == "llm-mentions"]
    assert len(llm_routes) == 15
    for route in llm_routes:
        assert route["estimate"]["base_usd"] == 0.1, route["name"]
        assert route["estimate"]["item_usd"] == 0.001, route["name"]
        assert estimate_cost(route["name"], items=1)["estimated_cost_usd"] == 0.101, route["name"]
        assert estimate_cost(route["name"], items=1000)["estimated_cost_usd"] == 1.1, route["name"]

    # Domain Technologies: $0.012 flat on domain-technologies; $0.012 + $0.0012/item on the other 5.
    assert estimate_cost("domain-technologies", items=100)["estimated_cost_usd"] == 0.012
    for name in (
        "domains-by-technology",
        "domains-by-html-terms",
        "aggregation-technologies",
        "technologies-summary",
        "technology-stats",
    ):
        assert estimate_cost(name)["estimated_cost_usd"] == 0.012, name
        assert estimate_cost(name, items=1000)["estimated_cost_usd"] == 1.212, name

    # Content Analysis: $0.024 flat on summary/sentiment/rating, $0.024 + $0.000036/row on search/trends.
    for name in ("content-search", "content-phrase-trends", "content-category-trends"):
        assert estimate_cost(name)["estimated_cost_usd"] == 0.024, name
        assert estimate_cost(name, items=1000)["estimated_cost_usd"] == 0.06, name
    for name in ("content-summary", "content-sentiment", "content-rating-distribution"):
        assert estimate_cost(name)["estimated_cost_usd"] == 0.024, name
        assert estimate_cost(name, items=1000)["estimated_cost_usd"] == 0.024, name

    # Additional calibrated routes: Backlinks, Labs, SERP, Business, Keywords, AI Keyword Volume.
    for name in ("referring-domains", "anchors", "backlinks-list"):
        assert estimate_cost(name, items=1000)["estimated_cost_usd"] == 0.06, name
    for name in ("bulk-traffic", "keywords-for-site", "historical-serp", "domain-intersection", "subdomains"):
        assert estimate_cost(name, items=1000)["estimated_cost_usd"] == 0.132, name
    assert estimate_cost("local-finder", depth=20)["estimated_cost_usd"] == 0.004
    assert estimate_cost("serp-ai-summary")["estimated_cost_usd"] == 0.01
    assert estimate_cost("serp-screenshot")["estimated_cost_usd"] == 0.004
    assert estimate_cost("business")["estimated_cost_usd"] == 0.0054
    assert estimate_cost("business-task-post")["estimated_cost_usd"] == 0.0015
    assert estimate_cost("volume")["estimated_cost_usd"] == 0.09
    assert estimate_cost("trends")["estimated_cost_usd"] == 0.011
    assert estimate_cost("ai-keyword-volume", items=1000)["estimated_cost_usd"] == 0.11

    # README must not describe _lite as "credit-smart".
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "credit-smart" not in readme.lower()
    assert "flattened `_lite`" in readme
