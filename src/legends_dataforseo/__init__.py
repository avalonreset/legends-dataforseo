"""Public, agent-neutral DataForSEO API v3 transport."""

__version__ = "0.2.0"

from .client import (
    AI_TIMEOUT_S, API_ROOT, ApiError, CONTENT_ANALYSIS_ENDPOINTS, CostLimitError, CredentialError,
    Credentials, LLM_MENTIONS_ENDPOINTS, LLM_RESPONSE_PROVIDERS, LLM_SCRAPER_PROVIDERS, RouteError,
    SERP_OPERATOR_COST_MULTIPLIER, SERP_TIMEOUT_S, UnverifiedSerpError, ai_mode, api_request,
    business, competitors, content_analysis, credential_status, demand, domain_technologies,
    estimate_cost, has_serp_cost_multiplier_operator, ledger_path, llm_mentions, llm_responses,
    llm_scraper, load_credentials, load_routes, maps, ranked_keywords, relevant_pages,
    resolve_poisoned_default, route_for, serp, serp_bulk, site_traffic, total_cost, write_json,
)
from .documentation import DocumentationError, docs_index, docs_read, docs_search, docs_sections
from .output import response_summary, response_view
from .serp_integrity import (
    ALLOW_POISONED_ENV,
    DECOY_THRESHOLDS,
    VERIFIED_BASES,
    allow_poisoned,
    apply_decoy_assessment,
    assess_decoy_signals,
    assess_serp_integrity,
    extract_breadcrumb_target,
    is_goto_wrapped_url,
    normalize_organic_item,
    normalize_serp_envelope,
    organic_item_site_key,
    organic_site_keys,
    overlap_ratio,
    site_key,
    stamp_envelope_verified,
    stamp_verified,
    WEBSITE_NAME_PLATFORMS,
    website_name_target,
)
from .truth_gate import (
    TRUTH_GATE_THRESHOLDS,
    evaluate_independent_consensus,
    firecrawl_search_view,
    load_firecrawl_api_key,
    verify_serp_envelope,
)
from .tasks import wait_task

__all__ = [
    "API_ROOT", "ApiError", "CostLimitError", "CredentialError", "Credentials",
    "RouteError", "api_request", "business", "competitors", "credential_status",
    "demand", "estimate_cost", "ledger_path", "load_credentials", "load_routes",
    "maps", "ranked_keywords", "relevant_pages", "route_for", "serp", "serp_bulk", "total_cost",
    "write_json", "__version__",
    "DocumentationError", "docs_index", "docs_read", "docs_search", "docs_sections",
    "response_summary", "response_view", "wait_task",
    "assess_serp_integrity", "extract_breadcrumb_target", "is_goto_wrapped_url",
    "normalize_organic_item", "normalize_serp_envelope",
    "DECOY_THRESHOLDS", "TRUTH_GATE_THRESHOLDS", "VERIFIED_BASES",
    "apply_decoy_assessment", "assess_decoy_signals", "organic_item_site_key", "organic_site_keys",
    "overlap_ratio", "site_key", "resolve_poisoned_default", "site_traffic",
    "ALLOW_POISONED_ENV", "AI_TIMEOUT_S", "CONTENT_ANALYSIS_ENDPOINTS",
    "LLM_MENTIONS_ENDPOINTS", "LLM_RESPONSE_PROVIDERS", "LLM_SCRAPER_PROVIDERS",
    "SERP_OPERATOR_COST_MULTIPLIER", "SERP_TIMEOUT_S", "UnverifiedSerpError", "allow_poisoned",
    "ai_mode", "content_analysis", "domain_technologies", "has_serp_cost_multiplier_operator",
    "llm_mentions", "llm_responses", "llm_scraper",
    "stamp_envelope_verified", "stamp_verified", "WEBSITE_NAME_PLATFORMS", "website_name_target",
    "evaluate_independent_consensus", "firecrawl_search_view", "load_firecrawl_api_key", "verify_serp_envelope",
]
