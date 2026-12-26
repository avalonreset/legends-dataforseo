"""Synchronous API v3 transport. No retries, prompts, or account switching."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import tempfile
import threading
import time
import warnings
from http.client import HTTPException
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, unquote_plus, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ._json import strict_json_loads

API_ROOT = "https://api.dataforseo.com/v3"
MAX_RESPONSE_BYTES = 50 * 1024 * 1024
MAX_ERROR_BYTES = 4 * 1024 * 1024
_MACOS_SYSTEM_SYMLINKS = {Path("/var"), Path("/tmp"), Path("/etc")}


_REPARSE_TAG_NAME_SURROGATE = 0x20000000  # WinNT IsReparseTagNameSurrogate
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_name_surrogate_reparse(st: Any) -> bool:
    """True for NTFS junctions/symlinks; allows non-surrogate cloud placeholders (e.g. OneDrive 0x9000001A)."""
    tag = getattr(st, "st_reparse_tag", 0) or 0
    if tag & _REPARSE_TAG_NAME_SURROGATE:
        return True
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return tag == 0 and bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _safe_local_path(value: Path | str) -> Path:
    """Refuse symlinks and Windows name-surrogate junctions across target and non-system ancestors."""
    path = Path(value).expanduser().absolute()
    for idx, part in enumerate((path, *path.parents)):
        if idx > 0 and sys.platform == "darwin" and part in _MACOS_SYSTEM_SYMLINKS:
            continue
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise ValueError("Refusing symlink or junction path.")
        try:
            st = part.lstat()
            if _is_name_surrogate_reparse(st):
                raise ValueError("Refusing reparse-point path.")
        except OSError:
            pass
    return path


class CredentialError(RuntimeError):
    """Credentials are missing or incomplete."""


class ApiError(RuntimeError):
    """Transport/envelope failure; task statuses remain caller-owned."""

    def __init__(self, message: str, *, response: dict[str, Any] | None = None,
                 http_status: int | None = None, request_may_have_completed: bool = False) -> None:
        super().__init__(message)
        self.response = response
        self.http_status = http_status
        self.request_may_have_completed = request_may_have_completed


class CostLimitError(ApiError):
    """A request was refused before HTTP by a local cost/confirmation guard."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.details = details


class UnverifiedSerpError(ApiError):
    """serp() could not verify the SERP (fail closed). `.response` holds the stamped envelope."""


class RouteError(ValueError):
    """Invalid endpoint, route, or request shape."""


@dataclass(frozen=True)
class Credentials:
    login: str = field(repr=False)
    password: str = field(repr=False)
    source: str = "explicit"

    def __post_init__(self) -> None:
        if not isinstance(self.login, str) or not isinstance(self.password, str):
            raise CredentialError("Credentials must be nonempty strings.")
        if not self.login or not self.password or ":" in self.login:
            raise CredentialError("Credentials are incomplete or the login is invalid.")


def _windows_user_environment(name: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
        return value if isinstance(value, str) and value else None
    except (ImportError, OSError):
        return None


def load_credentials() -> Credentials:
    """Read a complete process pair, otherwise a Windows user pair; never mix."""
    for lookup, source in ((os.environ.get, "process-env"),
                           (_windows_user_environment, "user-env")):
        login = lookup("DATAFORSEO_LOGIN") or lookup("DATAFORSEO_USERNAME")
        password = lookup("DATAFORSEO_PASSWORD")
        if login and password:
            return Credentials(login, password, source)
        if login or password:
            raise CredentialError("Incomplete DataForSEO credential pair in " + source + ".")
    raise CredentialError(
        "Set DATAFORSEO_LOGIN (or DATAFORSEO_USERNAME) and DATAFORSEO_PASSWORD "
        "in the process environment or Windows user environment."
    )


def credential_status() -> dict[str, Any]:
    try:
        credentials = load_credentials()
    except CredentialError:
        return {"present": False, "source": "missing-or-incomplete"}
    return {"present": True, "source": credentials.source}


def load_routes() -> dict[str, Any]:
    return json.loads(Path(__file__).with_name("routes.json").read_text(encoding="utf-8"))


def route_for(operation: str) -> dict[str, Any]:
    for route in load_routes()["routes"]:
        if operation.lower() in [route["name"], *route.get("aliases", [])]:
            return route
    raise RouteError("Unknown operation. Use 'legends-dataforseo routes' or a documented v3 path.")


SERP_OPERATOR_COST_MULTIPLIER = 5
_SERP_5X_OPERATOR_RE = re.compile(
    r"(?:^|[\s(|\"'+\[,;])[-+]?(?:allinanchor|allintext|allintitle|allinurl|cache|define|definition|"
    r"filetype|id|inanchor|info|intext|intitle|inurl|link|site):",
    re.IGNORECASE,
)


def has_serp_cost_multiplier_operator(keyword: Any) -> bool:
    """Return True when a Google organic SERP keyword triggers DataForSEO's 5x operator surcharge."""
    if not isinstance(keyword, str) or not keyword.strip():
        return False
    decoded = unquote_plus(unquote_plus(keyword))
    return bool(_SERP_5X_OPERATOR_RE.search(keyword) or _SERP_5X_OPERATOR_RE.search(decoded))


def _task_has_operator(task: dict[str, Any]) -> bool:
    if has_serp_cost_multiplier_operator(task.get("keyword")):
        return True
    for field_name in ("url", "search_param"):
        raw_val = task.get(field_name)
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        for candidate in (raw_val, unquote(raw_val), unquote_plus(unquote_plus(raw_val))):
            split = urlsplit(candidate)
            query = split.query
            if not query and field_name == "search_param":
                query = split.path.lstrip("?&")
            if not query:
                continue
            params = parse_qs(query, keep_blank_values=False)
            for param_name, values in params.items():
                norm_name = param_name.strip().lower()
                if norm_name in ("as_sitesearch", "as_filetype"):
                    if any(val.strip() for val in values):
                        return True
                elif norm_name in ("q", "as_q", "as_epq", "as_oq", "as_eq"):
                    for val in values:
                        if has_serp_cost_multiplier_operator(val):
                            return True
    return False


def _task_effective_depth(task: dict[str, Any]) -> int:
    depth = task.get("depth")
    d_val = 0
    if isinstance(depth, (int, float)) and not isinstance(depth, bool) and math.isfinite(depth) and depth > 0:
        d_val = math.ceil(depth)
    pages = task.get("max_crawl_pages")
    p_val = 0
    if isinstance(pages, (int, float)) and not isinstance(pages, bool) and math.isfinite(pages) and pages > 0:
        p_val = math.ceil(pages) * 10
    return max(d_val, p_val) or 10


def estimate_cost(operation: str, *, tasks: int = 1, depth: int = 0,
                  items: int = 0, keyword: str | None = None) -> dict[str, Any]:
    """Offline baseline estimate; applies the 5x Google organic operator surcharge when keyword is given."""
    if any(type(value) is not int for value in (tasks, depth, items)):
        raise ValueError("tasks, depth, and items must be integers")
    if tasks < 1 or depth < 0 or items < 0:
        raise ValueError("tasks must be positive; depth and items cannot be negative")
    route = route_for(operation)
    model = route.get("estimate")
    amount = None
    operator_multiplier = 1
    if not route["charged"]:
        amount = 0.0
    elif model:
        multiplier = max(1, math.ceil(depth / model["depth_unit"])) if model.get("depth_unit") else 1
        amount = round(tasks * (model["base_usd"] * multiplier + model.get("item_usd", 0) * items), 6)
        if route["path"].startswith(("/serp/google/organic/", "/serp/google/web_mode/")) and has_serp_cost_multiplier_operator(keyword):
            operator_multiplier = SERP_OPERATOR_COST_MULTIPLIER
            amount = round(amount * operator_multiplier, 6)
    result: dict[str, Any] = {
        "route": route["name"], "charged": route["charged"], "estimate_only": True,
        "tasks": tasks, "depth": depth, "items": items, "estimated_cost_usd": amount,
        "note": "Baseline only. Review current pricing and all task options before execution.",
    }
    if operator_multiplier > 1:
        result["operator_cost_multiplier"] = operator_multiplier
        result["note"] = (
            "Includes 5x Google organic search-operator surcharge. "
            "Review current pricing and all task options before execution."
        )
    return result


def _organic_serp_operator_floor(standard_path: str, payload: list[dict[str, Any]]) -> tuple[float, int]:
    """Return (minimum_baseline_usd, max_operator_multiplier) for Google organic SERP task payloads."""
    route_name = "serp-task-post" if standard_path.endswith("/task_post") else "serp"
    default_base = 0.0012 if route_name == "serp-task-post" else 0.002
    addon_page_usd = 0.0006 if route_name == "serp-task-post" else 0.002
    total = 0.0
    max_mult = 1
    for task in payload:
        kw_probe = "site:x" if _task_has_operator(task) else None
        d = _task_effective_depth(task)
        est = estimate_cost(route_name, tasks=1, depth=d, keyword=kw_probe)
        op_mult = int(est.get("operator_cost_multiplier") or 1)
        if op_mult > max_mult:
            max_mult = op_mult
        base_usd = float(est["estimated_cost_usd"] or round(default_base * op_mult, 6))
        resolve_usd = 0.0
        if task.get("resolve_poisoned_results") is True:
            resolve_est = estimate_cost(route_name, tasks=1, depth=10, keyword=kw_probe)
            resolve_usd = float(resolve_est["estimated_cost_usd"] or round(default_base * op_mult, 6))
        addons_usd = 0.0
        if task.get("load_async_ai_overview") is True:
            addons_usd += addon_page_usd
        if task.get("calculate_rectangles") is True:
            addons_usd += addon_page_usd
        paa_clicks = task.get("people_also_ask_click_depth")
        if isinstance(paa_clicks, (int, float)) and not isinstance(paa_clicks, bool) and math.isfinite(paa_clicks) and paa_clicks > 0:
            addons_usd += 0.00015 * min(4, math.ceil(paa_clicks))
        total += base_usd + resolve_usd + addons_usd
    return round(total, 6), max_mult


def _web_mode_serp_operator_floor(standard_path: str, payload: list[dict[str, Any]]) -> tuple[float, int]:
    """Return (minimum_baseline_usd, max_operator_multiplier) for Google Web Mode SERP task payloads."""
    is_queue = standard_path.endswith("/task_post")
    route_name = "web-mode-task-post" if is_queue else "web-mode"
    total = 0.0
    max_mult = 1
    for task in payload:
        kw_probe = "site:x" if _task_has_operator(task) else None
        d = _task_effective_depth(task)
        est = estimate_cost(route_name, tasks=1, depth=d, keyword=kw_probe)
        op_mult = int(est.get("operator_cost_multiplier") or 1)
        if op_mult > max_mult:
            max_mult = op_mult
        base_usd = float(est["estimated_cost_usd"] or round((0.0006 if is_queue else 0.002) * op_mult, 6))
        if is_queue and task.get("priority") == 2:
            base_usd = round(base_usd * 2, 6)
        addons_usd = 0.0
        if task.get("calculate_rectangles") is True:
            addons_usd += (0.0012 if task.get("priority") == 2 else 0.0006) if is_queue else 0.002
        total += base_usd + addons_usd
    return round(total, 6), max_mult


_INPUT_ITEM_FIELDS_BY_ROUTE: dict[str, str] = {
    "demand": "keywords",
    "intent": "keywords",
    "difficulty": "keywords",
    "ai-keyword-volume": "keywords",
    "bulk-traffic": "targets",
}


def _charged_post_route_for_path(standard_path: str) -> dict[str, Any] | None:
    for route in load_routes()["routes"]:
        if (
            route.get("method") == "POST"
            and route.get("charged")
            and route.get("estimate")
            and route.get("path") == standard_path
        ):
            return route
    return None


def _route_task_floor_items(route_name: str, task: dict[str, Any]) -> int:
    input_field = _INPUT_ITEM_FIELDS_BY_ROUTE.get(route_name)
    if input_field is not None:
        seq = task.get(input_field)
        return len(seq) if isinstance(seq, list) else 0
    raw_limit = task.get("limit")
    if (
        isinstance(raw_limit, (int, float))
        and not isinstance(raw_limit, bool)
        and math.isfinite(raw_limit)
        and raw_limit > 0
    ):
        return math.ceil(raw_limit)
    return 0


def _route_payload_floor(route: dict[str, Any], payload: list[dict[str, Any]]) -> float:
    """Return minimum baseline USD across a charged POST payload using routes.json."""
    model = route.get("estimate") or {}
    base_usd = float(model.get("base_usd") or 0.0)
    item_usd = float(model.get("item_usd") or 0.0)
    depth_unit = model.get("depth_unit")
    route_name = str(route.get("name") or "")
    total = 0.0
    for task in payload:
        depth_mult = 1
        if depth_unit:
            d_val = 0
            raw_d = task.get("depth")
            if (
                isinstance(raw_d, (int, float))
                and not isinstance(raw_d, bool)
                and math.isfinite(raw_d)
                and raw_d > 0
            ):
                d_val = math.ceil(raw_d)
            p_val = 0
            raw_p = task.get("max_crawl_pages")
            if (
                isinstance(raw_p, (int, float))
                and not isinstance(raw_p, bool)
                and math.isfinite(raw_p)
                and raw_p > 0
            ):
                p_val = math.ceil(raw_p) * int(depth_unit)
            eff_depth = max(d_val, p_val)
            if eff_depth > 0:
                depth_mult = max(1, math.ceil(eff_depth / depth_unit))
        items = _route_task_floor_items(route_name, task) if item_usd > 0 else 0
        total += base_usd * depth_mult + item_usd * items
    return round(total, 6)


_TASK_GET_PREFIX_RE = re.compile(
    r"^(/[A-Za-z0-9_/-]+/task_get/(?:advanced/|regular/|html/)?)([A-Za-z0-9_-]+)$",
    re.IGNORECASE,
)


def normalize_path(path: str) -> str:
    # Never accept a URL, query string, encoded traversal, or authority override.
    if not isinstance(path, str) or not re.fullmatch(
        r"/?[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*(?:\.[Aa][Ii])?", path
    ):
        raise RouteError("Use an API v3 relative endpoint path without URL, query, or traversal.")
    normalized = "/" + path.lstrip("/")
    if normalized[:4].lower() == "/v3/":
        normalized = normalized[3:]
    has_ai = normalized.lower().endswith(".ai")
    core = normalized[:-3] if has_ai else normalized
    m_get = _TASK_GET_PREFIX_RE.match(core)
    if m_get:
        core = m_get.group(1).lower() + m_get.group(2)
    else:
        core = core.lower()
    return core + (".ai" if has_ai else "")


def _known_free_get(path: str) -> bool:
    path = path.removesuffix(".ai")
    if re.fullmatch(r"/[a-z0-9_/-]+/task_get/(?:advanced/|regular/|html/)?[A-Za-z0-9_-]+", path):
        return True
    return any(route["method"] == "GET" and not route["charged"] and
               route["path"] == path for route in load_routes()["routes"])


def _money(value: float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(name + " must be a finite nonnegative number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(name + " must be a finite nonnegative number") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError(name + " must be a finite nonnegative number")
    return number


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Credentials must never follow a redirect to another host.


def _ssl_context():
    try:
        import certifi
        import ssl
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None


def _open(request: Request, timeout: float):
    ctx = _ssl_context()
    handlers = [ProxyHandler({}), _NoRedirect()]
    if ctx is not None:
        from urllib.request import HTTPSHandler
        handlers.insert(1, HTTPSHandler(context=ctx))
    return build_opener(*handlers).open(request, timeout=timeout)


def ledger_path() -> Path:
    configured = os.environ.get("LEGENDS_DATAFORSEO_LEDGER")
    if configured:
        return Path(configured).expanduser()
    state = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME")
                 or (Path.home() / ".local" / "state"))
    legacy = state / "legends-dataforseo-kit" / "cost-ledger.jsonl"
    return legacy if legacy.exists() else state / "legends-dataforseo" / "cost-ledger.jsonl"


def _append_ledger(path: str, result: dict[str, Any], consumer: str) -> None:
    target = _safe_local_path(ledger_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    # Route template only; do not persist task IDs or request/result bodies.
    endpoint = re.sub(r"(/task_get/(?:advanced/|regular/|html/)?)[^/]+$", r"\1{id}", path)
    row = {"ts": datetime.now(timezone.utc).isoformat(), "path": endpoint,
           "cost": result.get("cost"), "status_code": result.get("status_code"),
           "consumer": consumer}
    with target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, allow_nan=False) + "\n")


def api_request(
    path: str, payload: list[dict[str, Any]] | None = None, *,
    method: str | None = None, body: list[dict[str, Any]] | None = None,
    credentials: Credentials | None = None, timeout: float | None = None,
    log_cost: bool = False, confirm: bool = False, consumer: str = "python",
    estimated_cost_usd: float | None = None, max_cost_usd: float | None = None,
    bulk_research: bool = False,
) -> dict[str, Any]:
    """Return the original response envelope; never retry or raise on task status.

    confirm=True authorizes paid/unknown calls without interactive prompts.
    max_cost_usd checks a caller-reviewed estimate before HTTP. It cannot cap
    provider billing. Caller owns aggregate budget, task status, and polling.
    """
    normalized = normalize_path(path)
    standard_path = normalized.removesuffix(".ai")
    if payload is not None and body is not None:
        raise RouteError("Pass payload or body, not both.")
    payload = body if body is not None else payload
    verb = method.upper() if isinstance(method, str) else ("GET" if payload is None else "POST")
    if method is not None and not isinstance(method, str):
        raise RouteError("method must be GET or POST.")
    if verb not in {"GET", "POST"}:
        raise RouteError("Only GET and POST are supported.")
    if verb == "GET" and payload is not None:
        raise RouteError("GET cannot have a body.")
    if verb == "POST" and (not isinstance(payload, list) or not payload or
                           any(not isinstance(task, dict) for task in payload)):
        raise RouteError("POST requires a nonempty JSON task array (list of objects).")
    if verb == "POST" and normalized.startswith("/serp/") and "/live/" in normalized and len(payload) != 1:
        raise RouteError("Live SERP requests accept one task per call.")
    if verb == "POST" and standard_path.startswith("/serp/") and standard_path.endswith("/task_post") and len(payload) > 100:
        raise RouteError("SERP queue requests accept at most 100 tasks per call.")
    if (
        verb == "POST"
        and standard_path.startswith("/ai_optimization/")
        and ("/live/" in standard_path or standard_path.endswith("/live"))
        and not standard_path.startswith("/ai_optimization/ai_keyword_data/")
        and len(payload) != 1
    ):
        raise RouteError("Live AI Optimization scraper, response, and mentions requests accept one task per call.")
    if verb == "POST" and standard_path.startswith("/ai_optimization/") and standard_path.endswith("/task_post") and len(payload) > 100:
        raise RouteError("AI Optimization queue requests accept at most 100 tasks per call.")
    if verb == "POST" and standard_path == "/appendix/goto_url_converter":
        for task in payload:
            urls = task.get("goto_urls")
            if not isinstance(urls, list) or not urls or any(not isinstance(u, str) or not u.strip() for u in urls):
                raise RouteError("goto_url_converter requires each task to include a nonempty goto_urls list of URL strings.")
            if len(urls) > 100:
                raise RouteError("goto_url_converter accepts at most 100 URLs in goto_urls per task.")
    if timeout is None:
        if standard_path.startswith("/serp/"):
            timeout = SERP_TIMEOUT_S
        elif standard_path.startswith("/ai_optimization/"):
            timeout = AI_TIMEOUT_S
        else:
            timeout = 90.0
    timeout = _money(timeout, "timeout")
    if timeout == 0:
        raise ValueError("timeout must be positive")
    if type(confirm) is not bool:
        raise ValueError("confirm must be a boolean")
    if type(bulk_research) is not bool:
        raise ValueError("bulk_research must be a boolean")
    if (verb == "POST" or not _known_free_get(normalized)) and not confirm:
        raise CostLimitError("Paid or unclassified requests require confirm=True before HTTP.")
    resolve_sent: bool | None = None
    operator_mult = 1
    floor_usd: float | None = None
    floor_route: str | None = None
    caller_estimate: float | None = None
    if verb == "POST" and _is_organic_serp_request_path(standard_path):
        payload, _ = _enforce_resolve(payload, bulk_research=bulk_research)
        resolve_sent = all(task.get("resolve_poisoned_results") is True for task in payload)
        if estimated_cost_usd is not None:
            est_val = _money(estimated_cost_usd, "estimated_cost_usd")
            caller_estimate = est_val
            floor_usd, operator_mult = _organic_serp_operator_floor(standard_path, payload)
            estimated_cost_usd = max(est_val, floor_usd)
    elif verb == "POST" and _is_web_mode_serp_request_path(standard_path) and estimated_cost_usd is not None:
        est_val = _money(estimated_cost_usd, "estimated_cost_usd")
        caller_estimate = est_val
        floor_usd, operator_mult = _web_mode_serp_operator_floor(standard_path, payload)
        floor_route = "web-mode-task-post" if standard_path.endswith("/task_post") else "web-mode"
        estimated_cost_usd = max(est_val, floor_usd)
    elif verb == "POST" and estimated_cost_usd is not None:
        matched_route = _charged_post_route_for_path(standard_path)
        if matched_route is not None:
            est_val = _money(estimated_cost_usd, "estimated_cost_usd")
            caller_estimate = est_val
            floor_usd = _route_payload_floor(matched_route, payload)
            floor_route = matched_route["name"]
            estimated_cost_usd = max(est_val, floor_usd)
    estimate = None if estimated_cost_usd is None else _money(estimated_cost_usd, "estimated_cost_usd")
    limit = None if max_cost_usd is None else _money(max_cost_usd, "max_cost_usd")
    if limit is not None:
        if estimate is None:
            raise CostLimitError("max_cost_usd requires a reviewed estimated_cost_usd.")
        if estimate > limit:
            if operator_mult > 1 and floor_usd is not None and floor_usd > limit:
                raise CostLimitError(
                    f"Request estimate exceeds max_cost_usd (${limit:.6g}) due to DataForSEO's "
                    f"{operator_mult}x Google search-operator surcharge floor (${floor_usd:.6g}); "
                    "no HTTP request made.",
                    details={
                        "operator_cost_multiplier": operator_mult,
                        "operator_baseline_cost_usd": floor_usd,
                        "max_cost_usd": limit,
                        "caller_estimated_cost_usd": caller_estimate,
                    },
                )
            if (
                floor_route is not None
                and floor_usd is not None
                and floor_usd > limit
                and (caller_estimate is None or caller_estimate <= limit)
            ):
                raise CostLimitError(
                    f"Request estimate exceeds max_cost_usd (${limit:.6g}) due to the {floor_route} "
                    f"route baseline floor (${floor_usd:.6g}); no HTTP request made.",
                    details={
                        "route": floor_route,
                        "route_baseline_cost_usd": floor_usd,
                        "max_cost_usd": limit,
                        "caller_estimated_cost_usd": caller_estimate,
                    },
                )
            raise CostLimitError("Request estimate exceeds max_cost_usd; no HTTP request made.")
    try:
        encoded = None if payload is None else json.dumps(payload, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise RouteError("Task body must contain JSON-compatible finite values.") from None
    auth = credentials if credentials is not None else load_credentials()
    from . import __version__
    authorization = base64.b64encode(f"{auth.login}:{auth.password}".encode("utf-8")).decode("ascii")
    request = Request(API_ROOT + normalized, data=encoded, method=verb,
                      headers={"Authorization": "Basic " + authorization,
                               "Content-Type": "application/json",
                               "User-Agent": "legends-dataforseo/" + __version__})
    try:
        with _open(request, timeout) as response:
            raw_body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw_body) > MAX_RESPONSE_BYTES:
            raise ApiError("DataForSEO response exceeds maximum size limit; request was not retried.",
                           request_may_have_completed=verb == "POST")
        result = strict_json_loads(raw_body)
    except HTTPError as exc:
        try:
            raw_err = exc.read(MAX_ERROR_BYTES + 1)
            rejected = strict_json_loads(raw_err) if len(raw_err) <= MAX_ERROR_BYTES else None
        except (ValueError, UnicodeError, RecursionError, OSError, HTTPException):
            rejected = None
        finally:
            exc.close()
        raise ApiError(f"DataForSEO returned HTTP {exc.code}; request was not retried.",
                       response=rejected if isinstance(rejected, dict) else None,
                       http_status=exc.code, request_may_have_completed=verb == "POST") from None
    except (URLError, OSError, TimeoutError, HTTPException):
        raise ApiError("DataForSEO transport failed; request was not retried. Check task state before resubmission.",
                       request_may_have_completed=verb == "POST") from None
    except (ValueError, UnicodeError, RecursionError):
        raise ApiError("DataForSEO returned invalid JSON; request was not retried.",
                       request_may_have_completed=verb == "POST") from None
    if not isinstance(result, dict):
        raise ApiError("DataForSEO returned a non-object JSON response.",
                       request_may_have_completed=verb == "POST")
    if log_cost:
        try:
            _append_ledger(normalized, result, consumer)
        except (OSError, ValueError, TypeError):
            # A local disk failure must not hide a paid response or suggest retry.
            try:
                warnings.warn("Cost ledger write failed; preserve the returned response and do not repeat the request.",
                              RuntimeWarning, stacklevel=2)
            except Warning:
                # Even -W error must not discard the response to a completed call.
                pass
    if result.get("status_code") != 20000:
        raise ApiError("DataForSEO rejected the response envelope; inspect ApiError.response.", response=result)
    if _is_organic_serp_result_path(standard_path) or _is_web_mode_serp_result_path(standard_path):
        from .serp_integrity import normalize_serp_envelope, stamp_envelope_verified
        normalize_serp_envelope(result, endpoint=standard_path)
        # Raw calls (live pulls and queued task_get) skip serp()'s optional verification pull.
        # task_get and web_mode have resolve_sent None, so protection is read from the task data echo.
        stamp_envelope_verified(result, verification={"status": "not_run"}, resolve_sent=resolve_sent)
    return result


# Resolved pulls can take 66 s+; never let a timeout turn protection into a transport error.
SERP_TIMEOUT_S = 300.0
# Live AI Optimization scraper, response, and mentions calls are documented at up to 120 s execution time.
AI_TIMEOUT_S = 180.0
LLM_SCRAPER_PROVIDERS = ("chatgpt", "gemini")
LLM_RESPONSE_PROVIDERS = ("chatgpt", "claude", "gemini", "perplexity")
LLM_MENTIONS_ENDPOINTS: dict[str, str] = {
    "search": "mentions",
    "target-metrics": "llm-mentions-aggregated",
    "target-metrics-lite": "llm-mentions-target-metrics-lite",
    "multi-target": "llm-mentions-multi-target",
    "top-domains": "llm-mentions-top-domains",
    "top-domains-lite": "llm-mentions-top-domains-lite",
    "top-pages": "llm-mentions-top-pages",
    "top-pages-lite": "llm-mentions-top-pages-lite",
    "top-brands": "llm-mentions-top-brands",
    "top-brands-lite": "llm-mentions-top-brands-lite",
    "top-brand-categories": "llm-mentions-top-brand-categories",
    "top-brand-categories-lite": "llm-mentions-top-brand-categories-lite",
    "historical": "llm-mentions-historical",
    "timeseries-delta": "llm-mentions-timeseries-delta",
    "timeseries-new-lost": "llm-mentions-timeseries-new-lost",
}
CONTENT_ANALYSIS_ENDPOINTS: dict[str, str] = {
    "search": "content-search",
    "summary": "content-summary",
    "sentiment": "content-sentiment",
    "rating-distribution": "content-rating-distribution",
    "phrase-trends": "content-phrase-trends",
    "category-trends": "content-category-trends",
}
# Requests that must carry resolve_poisoned_results (live pulls and standard-queue task_post).
_ORGANIC_REQUEST_RE = re.compile(r"^/serp/google/organic/(?:live/(?:advanced|regular|html)|task_post)$")
# Responses that carry organic items to normalize and stamp (live pulls and standard-queue task_get).
_ORGANIC_RESULT_RE = re.compile(
    r"^/serp/google/organic/(?:live/(?:advanced|regular|html)|task_get/(?:advanced|regular|html)/[A-Za-z0-9_-]+)$")
# Google Web Mode (udm=14 Web tab) requests: omit resolve_poisoned_results, keep 5x operator & depth floors.
_WEB_MODE_REQUEST_RE = re.compile(r"^/serp/google/web_mode/(?:live/(?:advanced|regular|html)|task_post)$")
# Google Web Mode responses also carry /goto-wrapped organic items that must be normalized and stamped unprotected.
_WEB_MODE_RESULT_RE = re.compile(
    r"^/serp/google/web_mode/(?:live/(?:advanced|regular|html)|task_get/(?:advanced|regular|html)/[A-Za-z0-9_-]+)$")


def _is_organic_serp_request_path(standard_path: str) -> bool:
    return bool(_ORGANIC_REQUEST_RE.match(standard_path))


def _is_organic_serp_result_path(standard_path: str) -> bool:
    return bool(_ORGANIC_RESULT_RE.match(standard_path))


def _is_web_mode_serp_request_path(standard_path: str) -> bool:
    return bool(_WEB_MODE_REQUEST_RE.match(standard_path))


def _is_web_mode_serp_result_path(standard_path: str) -> bool:
    return bool(_WEB_MODE_RESULT_RE.match(standard_path))


# Backward-compatible alias (0.1.12 drafts).
_is_organic_task_path = _is_organic_serp_request_path


_WEB_UDM_RE = re.compile(r"(?:^|[?&;\s])udm\s*=\s*(?:14|web)(?:$|[&#;\s])", re.IGNORECASE)


def _web_mode(task: dict[str, Any]) -> bool:
    for key in ("url", "search_param"):
        raw = task.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        decoded = unquote_plus(unquote_plus(raw))
        if _WEB_UDM_RE.search(raw) or _WEB_UDM_RE.search(decoded):
            return True
        for candidate in (raw, unquote_plus(raw), decoded):
            split = urlsplit(candidate)
            query = split.query or (split.path.lstrip("?&") if key == "search_param" else "")
            if not query:
                continue
            params = parse_qs(query, keep_blank_values=False)
            for param_name, values in params.items():
                if param_name.strip().lower() == "udm":
                    if any(val.strip().lower() in {"14", "web"} for val in values):
                        return True
    return False


def _enforce_resolve(
    payload: list[dict[str, Any]],
    *,
    bulk_research: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Enforce resolve_poisoned_results per caller class on Google organic SERP tasks.

    Client/dossier (default, bulk_research=False): injects resolve_poisoned_results=true
    unless LEGENDS_DFS_ALLOW_POISONED=1 plus explicit resolve_poisoned_results=false.
    Bulk research (bulk_research=True): explicitly sets resolve_poisoned_results=false on
    every task so DataForSEO's Dec 21 server-side default never doubles bulk costs;
    results are stamped unprotected/unverified.
    """
    from .serp_integrity import ALLOW_POISONED_ENV, allow_poisoned
    escape = allow_poisoned()
    out: list[dict[str, Any]] = []
    injected = 0
    for task in payload:
        body = dict(task)
        value = body.get("resolve_poisoned_results", None)
        is_web = _web_mode(body)
        if is_web and value is True:
            raise RouteError(
                "udm=14 / udm=web cannot be combined with resolve_poisoned_results=true; "
                "DataForSEO rejects this parameter combination. Use /serp/google/web_mode/* (web-mode routes) "
                "for Google Web Mode SERPs."
            )
        if bulk_research:
            if value is True:
                raise RouteError(
                    "bulk_research=True conflicts with resolve_poisoned_results=True; "
                    "omit bulk_research for protected client/dossier pulls."
                )
            if value is not None and value is not False:
                raise RouteError("resolve_poisoned_results must be False or omitted when bulk_research=True.")
            body["resolve_poisoned_results"] = False
            out.append(body)
            continue
        if is_web and not escape:
            raise RouteError("udm=14 / udm=web cannot be combined with resolve_poisoned_results; such tasks bypass "
                             f"decoy defense and need {ALLOW_POISONED_ENV}=1 (results are stamped unprotected), "
                             "or use /serp/google/web_mode/* (web-mode routes) for Google Web Mode SERPs.")
        if value is None and not is_web:
            body["resolve_poisoned_results"] = True
            injected += 1
        elif value is not True and not escape:
            raise RouteError("Google organic SERP tasks must send resolve_poisoned_results=true (decoy defense). "
                             f"Set {ALLOW_POISONED_ENV}=1 to send unprotected tasks; results are stamped unprotected.")
        # resolve_goto_urls is NOT forced here: it adds redirect-unwrap latency (up to ~40 s on deep
        # pulls). serp() opts in for depth <= 10; raw callers pass it explicitly when they want it.
        out.append(body)
    return out, injected


_DECOY_STATUSES = frozenset({"suspect_poisoned", "suspect_decoy"})
# DataForSEO transient task errors (40101 "Internal SE Server Error", seen on ~12% of bench pulls and
# reproducibly on concurrent same-keyword requests). Errored tasks report cost 0.
TRANSIENT_TASK_CODES = frozenset({40101})
TRANSIENT_BACKOFF_S = (2.0, 5.0, 10.0)
_sleep = time.sleep
_SERP_KEY_GUARD = threading.Lock()
_SERP_KEY_LOCKS: dict[str, threading.Lock] = {}


def resolve_poisoned_default() -> bool:
    """0.1.12: resolve_poisoned_results is mandatory on Google organic SERPs (always True).

    The only way to send a task without it is LEGENDS_DFS_ALLOW_POISONED=1 plus an explicit
    resolve_poisoned_results=False, and those results are stamped unprotected.
    """
    return True


def _serp_key_lock(keyword: Any) -> threading.Lock:
    key = " ".join(str(keyword).lower().split())
    with _SERP_KEY_GUARD:
        return _SERP_KEY_LOCKS.setdefault(key, threading.Lock())


def _serp_integrities(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for task in envelope.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        for res_obj in task.get("result") or []:
            if isinstance(res_obj, dict) and isinstance(res_obj.get("serp_integrity"), dict):
                found.append(res_obj["serp_integrity"])
    return found


def _serp_status(envelope: dict[str, Any]) -> str:
    statuses = [i.get("status") for i in _serp_integrities(envelope)]
    if "unverified_decoy" in statuses:
        return "unverified_decoy"
    if "suspect_poisoned" in statuses:
        return "suspect_poisoned"
    if "suspect_decoy" in statuses:
        return "suspect_decoy"
    return "clean" if statuses else "unassessed"


def _serp_is_suspect_poisoned(envelope: dict[str, Any]) -> bool:
    return _serp_status(envelope) == "suspect_poisoned"


def _serp_first_block(envelope: dict[str, Any]) -> dict[str, Any] | None:
    for task in envelope.get("tasks") or []:
        if isinstance(task, dict):
            for res_obj in task.get("result") or []:
                if isinstance(res_obj, dict) and isinstance(res_obj.get("items"), list):
                    return res_obj
    return None


def _attach_serp_retry_metadata(
    envelope: dict[str, Any],
    *,
    retry_attempts: int,
    attempt_task_ids: list[str],
    labs_competitors_items: list[dict[str, Any]] | None = None,
    budget_exhausted: bool = False,
) -> None:
    for task in envelope.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        for res_obj in task.get("result") or []:
            if not isinstance(res_obj, dict):
                continue
            integrity = res_obj.get("serp_integrity")
            if isinstance(integrity, dict):
                integrity["retry_attempts"] = retry_attempts
                integrity["attempt_task_ids"] = list(attempt_task_ids)
                if budget_exhausted:
                    integrity["budget_exhausted"] = True
            if labs_competitors_items is not None:
                res_obj["labs_competitors"] = labs_competitors_items


def _traffic_cache_path() -> Path:
    configured = os.environ.get("LEGENDS_DATAFORSEO_TRAFFIC_CACHE")
    if configured:
        return Path(configured).expanduser()
    return ledger_path().parent / "site-traffic-cache.json"


def site_traffic(
    sites: list[str],
    *,
    location_code: int = 2840,
    language_code: str = "en",
    max_age_days: int = 30,
    **request_options: Any,
) -> dict[str, float]:
    """Organic ETV per site from Labs bulk traffic estimation, cached locally (site -> etv)."""
    from .serp_integrity import site_key
    keys = [k for k in dict.fromkeys(site_key(s) for s in sites) if k]
    if not keys:
        return {}
    cache_file = _safe_local_path(_traffic_cache_path())
    try:
        cache = strict_json_loads(cache_file.read_bytes()) if cache_file.exists() else {}
    except (OSError, ValueError, UnicodeError, RecursionError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    now = datetime.now(timezone.utc)
    bucket = f"{location_code}:{language_code}"
    rows = cache.get(bucket) if isinstance(cache.get(bucket), dict) else {}
    fresh: dict[str, float] = {}
    for key in keys:
        row = rows.get(key)
        try:
            age = (now - datetime.fromisoformat(row["ts"])).days if isinstance(row, dict) else None
        except (KeyError, TypeError, ValueError):
            age = None
        if age is not None and age <= max_age_days and isinstance(row.get("etv"), (int, float)):
            fresh[key] = float(row["etv"])
    missing = [k for k in keys if k not in fresh]
    if missing:
        response = api_request(route_for("bulk-traffic")["path"],
                               [{"targets": missing, "location_code": location_code,
                                 "language_code": language_code, "item_types": ["organic"]}],
                               **request_options)
        for task in response.get("tasks") or []:
            for res_obj in (task.get("result") or []) if isinstance(task, dict) else []:
                for item in (res_obj.get("items") or []) if isinstance(res_obj, dict) else []:
                    if not isinstance(item, dict):
                        continue
                    key = site_key(item.get("target"))
                    metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
                    organic = metrics.get("organic") if isinstance(metrics.get("organic"), dict) else {}
                    etv = organic.get("etv")
                    if key and isinstance(etv, (int, float)) and not isinstance(etv, bool):
                        fresh[key] = float(etv)
                        rows[key] = {"etv": float(etv), "ts": now.isoformat()}
        for key in missing:
            if key not in fresh:
                # Labs knows nothing about the site: treat as zero-traffic filler evidence.
                fresh[key] = 0.0
                rows[key] = {"etv": 0.0, "ts": now.isoformat()}
        cache[bucket] = rows
        tmp_file: Path | None = None
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=cache_file.parent, delete=False
            ) as handle:
                tmp_file = Path(handle.name)
                json.dump(cache, handle, allow_nan=False)
            try:
                os.chmod(tmp_file, 0o600)
            except OSError:
                pass
            tmp_file.replace(cache_file)
        except OSError:
            pass
        finally:
            if tmp_file is not None:
                try:
                    tmp_file.unlink(missing_ok=True)
                except OSError:
                    pass
    return fresh


def serp(keyword: str, **options: Any) -> dict[str, Any]:
    """Fail-closed Google organic SERP; see _serp_impl for parameters.

    Same-keyword calls are serialized in-process (concurrent same-keyword DataForSEO requests
    reproducibly return 40101).
    """
    with _serp_key_lock(keyword):
        return _serp_impl(keyword, **options)


def _serp_impl(
    keyword: str,
    *,
    location_code: int | None = 2840,
    location_name: str | None = None,
    location_coordinate: str | None = None,
    language_code: str = "en",
    depth: int = 10,
    device: str | None = None,
    os: str | None = None,
    max_poison_retries: int = 2,
    labs_fallback: bool = False,
    resolve_poisoned_results: bool | None = None,
    incumbent_sites: list[str] | None = None,
    verify_no_swap: bool = False,
    allow_unverified: bool = False,
    resolve_goto_urls: bool | None = None,
    consensus_provider: Any = "firecrawl",
    independent_sites: list[str] | None = None,
    independent_items: list[dict[str, Any]] | None = None,
    country: str = "US",
    local_maps_check: bool = False,
    maps_sites: list[str] | None = None,
    consensus_thresholds: dict[str, Any] | None = None,
    bulk_research: bool = False,
    **request_options: Any,
) -> dict[str, Any]:
    """One fail-closed Google organic live task gated by independent cross-provider consensus.

    resolve_poisoned_results is always sent. resolve_poisoned_results=False is refused unless
    LEGENDS_DFS_ALLOW_POISONED=1, and such results are stamped integrity "unprotected".
    Every protected SERP (whether from_web > 0 or from_web == 0) is verified against an
    independent search view (default: Firecrawl /v2/search, or caller-supplied independent_sites /
    independent_items / consensus_provider callable). Disagreement triggers bounded DataForSEO
    re-pulls (within max_poison_retries and max_cost_usd), then AIO-corroborated repair if
    available, else fails closed with UnverifiedSerpError unless allow_unverified=True.
    """
    import time as _time
    from .serp_integrity import (
        ALLOW_POISONED_ENV,
        DECOY_THRESHOLDS,
        allow_poisoned,
        apply_decoy_assessment,
        assess_decoy_signals,
        assess_serp_integrity,
        organic_site_keys,
        overlap_ratio,
        site_key,
        stamp_verified,
    )
    from .truth_gate import (
        TRUTH_GATE_THRESHOLDS,
        evaluate_independent_consensus,
        fetch_independent_view,
        try_aio_corroborated_repair,
    )

    if not isinstance(keyword, str) or not keyword.strip():
        raise RouteError("keyword must be a nonempty string.")
    if type(depth) is not int or depth < 1 or depth > 200:
        raise ValueError("depth must be an integer between 1 and 200")
    if type(max_poison_retries) is not int or max_poison_retries < 0:
        raise ValueError("max_poison_retries must be a nonnegative integer")
    if type(verify_no_swap) is not bool:
        raise ValueError("verify_no_swap must be a boolean")
    if type(allow_unverified) is not bool:
        raise ValueError("allow_unverified must be a boolean")
    if type(local_maps_check) is not bool:
        raise ValueError("local_maps_check must be a boolean")
    if type(bulk_research) is not bool:
        raise ValueError("bulk_research must be a boolean")
    if resolve_goto_urls is not None and type(resolve_goto_urls) is not bool:
        raise ValueError("resolve_goto_urls must be a boolean or None")
    if consensus_provider not in ("firecrawl", "none", None) and not callable(consensus_provider):
        raise ValueError("consensus_provider must be 'firecrawl', 'none', None, or a callable")
    if not isinstance(country, str) or not re.fullmatch(r"[A-Za-z]{2}", country):
        raise ValueError("country must be a 2-letter ASCII ISO code (e.g. 'US')")
    if independent_sites is not None:
        if isinstance(independent_sites, (str, bytes)) or not isinstance(independent_sites, (list, tuple)) or not independent_sites:
            raise ValueError("independent_sites must be a nonempty list of site strings")
        if any(not isinstance(s, str) or not s.strip() for s in independent_sites):
            raise ValueError("independent_sites must be a nonempty list of site strings")
    if independent_items is not None:
        if isinstance(independent_items, (str, bytes)) or not isinstance(independent_items, (list, tuple)) or not independent_items:
            raise ValueError("independent_items must be a nonempty list of item mappings")
        for _item in independent_items:
            if not isinstance(_item, dict):
                raise ValueError("independent_items must be a nonempty list of item mappings")
            _url = _item.get("url")
            _dom = _item.get("resolved_domain") or _item.get("domain")
            if _url is not None:
                if not isinstance(_url, str) or not _url.strip() or urlsplit(_url.strip()).scheme not in ("http", "https") or not urlsplit(_url.strip()).hostname:
                    raise ValueError("independent_items entries must carry a valid http(s) url or domain")
            elif not isinstance(_dom, str) or not _dom.strip():
                raise ValueError("independent_items entries must carry a valid http(s) url or domain")
    if consensus_thresholds is not None:
        if not isinstance(consensus_thresholds, dict):
            raise ValueError("consensus_thresholds must be a mapping or None")
        _unknown = sorted(set(consensus_thresholds) - set(TRUTH_GATE_THRESHOLDS))
        if _unknown:
            raise ValueError(f"unknown consensus_thresholds keys: {', '.join(_unknown)}")
        for _k, _v in consensus_thresholds.items():
            if _k.endswith("require_rank1"):
                if type(_v) is not bool:
                    raise ValueError(f"consensus_thresholds[{_k}] must be a boolean")
            elif _k in ("aio_repair_min_sites", "aio_repair_min_items"):
                if type(_v) is not int or _v < 1:
                    raise ValueError(f"consensus_thresholds[{_k}] must be a positive integer")
            elif isinstance(_v, bool) or not isinstance(_v, (int, float)) or not math.isfinite(float(_v)) or not 0.0 <= float(_v) <= 1.0:
                raise ValueError(f"consensus_thresholds[{_k}] must be a number between 0 and 1")
    if bulk_research:
        if resolve_poisoned_results is True:
            raise ValueError(
                "bulk_research=True conflicts with resolve_poisoned_results=True; "
                "omit bulk_research for protected client/dossier pulls."
            )
        if resolve_poisoned_results not in (None, False):
            raise ValueError("resolve_poisoned_results must be a boolean or None")
        resolve = False
    elif resolve_poisoned_results is None or resolve_poisoned_results is True:
        resolve = True
    elif resolve_poisoned_results is False:
        if not allow_poisoned():
            raise ValueError("resolve_poisoned_results=False is refused (decoy defense is mandatory). Set "
                             f"{ALLOW_POISONED_ENV}=1 to pull an unprotected SERP; it is stamped unprotected.")
        resolve = False
    else:
        raise ValueError("resolve_poisoned_results must be a boolean or None")
    task: dict[str, Any] = {"keyword": keyword}
    if location_coordinate is not None:
        task["location_coordinate"] = location_coordinate
    elif location_name is not None:
        task["location_name"] = location_name
    else:
        task["location_code"] = 2840 if location_code is None else location_code
    task["language_code"] = language_code
    task["depth"] = depth
    if device is not None:
        task["device"] = device
    if os is not None:
        task["os"] = os
    if resolve_goto_urls is None:
        resolve_goto_urls = (not bulk_research) and (depth <= 10)
    if resolve_goto_urls:
        task["resolve_goto_urls"] = True

    path = route_for("serp")["path"]
    op_mult = SERP_OPERATOR_COST_MULTIPLIER if has_serp_cost_multiplier_operator(keyword) else 1
    base_step = float(
        estimate_cost(
            "serp",
            tasks=1,
            depth=depth,
            keyword=keyword,
        )["estimated_cost_usd"]
        or round(0.002 * op_mult, 6)
    )
    resolve_surcharge = float(
        estimate_cost("serp", tasks=1, depth=10, keyword=keyword)["estimated_cost_usd"]
        or round(0.002 * op_mult, 6)
    )

    def _step_estimate(with_resolve: bool) -> float:
        return round(base_step + (resolve_surcharge if with_resolve else 0.0), 6)

    serp_step_estimate = _step_estimate(resolve)
    labs_floor = max(
        0.015,
        float(estimate_cost("competitors", tasks=1, items=20)["estimated_cost_usd"] or 0.015),
    )
    if request_options.get("max_cost_usd") is not None:
        cap = _money(request_options["max_cost_usd"], "max_cost_usd")
        if request_options.get("estimated_cost_usd") is None:
            raise CostLimitError("max_cost_usd requires a reviewed estimated_cost_usd.")
        caller_est = _money(request_options["estimated_cost_usd"], "estimated_cost_usd")
        required_floor = round(serp_step_estimate + labs_floor, 6) if labs_fallback else serp_step_estimate
        if cap < required_floor:
            if op_mult > 1:
                raise CostLimitError(
                    f"Request estimate exceeds max_cost_usd (${cap:.6g}) due to DataForSEO's "
                    f"{op_mult}x Google search-operator surcharge floor (${required_floor:.6g}); "
                    "no HTTP request made.",
                    details={
                        "operator_cost_multiplier": op_mult,
                        "operator_baseline_cost_usd": serp_step_estimate,
                        "required_min_cost_usd": required_floor,
                        "max_cost_usd": cap,
                        "caller_estimated_cost_usd": caller_est,
                    },
                )
            raise CostLimitError("Request estimate exceeds max_cost_usd; no HTTP request made.")
        first_opts = dict(request_options)
        first_opts["estimated_cost_usd"] = max(serp_step_estimate, caller_est)
    else:
        first_opts = request_options

    attempts: list[dict[str, Any]] = []

    def _step_spend(envelope: dict[str, Any], default_est: float) -> float:
        cost = envelope.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost > 0:
            return max(float(cost), default_est)
        return default_est

    def _apply_caller_incumbents(envelope: dict[str, Any]) -> None:
        if not incumbent_sites:
            return
        for t in envelope.get("tasks") or []:
            if not isinstance(t, dict):
                continue
            t_data = t.get("data") if isinstance(t.get("data"), dict) else None
            for res_obj in t.get("result") or []:
                if isinstance(res_obj, dict) and isinstance(res_obj.get("serp_integrity"), dict):
                    apply_decoy_assessment(
                        res_obj["serp_integrity"],
                        assess_decoy_signals(res_obj, task_data=t_data, incumbent_sites=incumbent_sites),
                    )

    def _run(body: dict[str, Any], opts: dict[str, Any], reason: str) -> dict[str, Any]:
        req_opts = {**opts, "bulk_research": True} if bulk_research else opts
        for transient_try in range(len(TRANSIENT_BACKOFF_S) + 1):
            started = _time.perf_counter()
            envelope = api_request(path, [body], **req_opts)
            latency = round((_time.perf_counter() - started) * 1000.0, 1)
            _apply_caller_incumbents(envelope)
            reported = envelope.get("cost")
            valid_cost = (
                float(reported)
                if isinstance(reported, (int, float)) and not isinstance(reported, bool) and math.isfinite(reported)
                else None
            )
            tasks = [t for t in (envelope.get("tasks") or []) if isinstance(t, dict)]
            codes = [t.get("status_code") for t in tasks]
            transient = bool(codes) and all(c in TRANSIENT_TASK_CODES for c in codes) and not (
                valid_cost is not None and valid_cost > 0
            )
            attempts.append({
                "attempt": len(attempts) + 1,
                "reason": reason if transient_try == 0 else f"{reason}:transient_retry_{transient_try}",
                "task_ids": [str(t["id"]) for t in tasks if t.get("id")],
                "task_status_codes": codes,
                "resolve_poisoned_results": body.get("resolve_poisoned_results") is True,
                "cost_usd": valid_cost,
                "latency_ms": latency,
                "status": _serp_status(envelope),
            })
            if not transient or transient_try == len(TRANSIENT_BACKOFF_S):
                return envelope
            _sleep(TRANSIENT_BACKOFF_S[transient_try])
        return envelope

    # Explicit False under the escape hatch; api_request would otherwise inject True.
    task["resolve_poisoned_results"] = resolve
    result = _run(task, first_opts, "initial")
    spent_usd = _step_spend(result, serp_step_estimate)
    budget_exhausted = False

    def _provider_resolve(envelope: dict[str, Any]) -> str | None:
        for integrity in _serp_integrities(envelope):
            decoy = integrity.get("decoy")
            if isinstance(decoy, dict):
                return decoy.get("provider_resolve")
        return None

    def _from_web_count(envelope: dict[str, Any]) -> int:
        for integrity in _serp_integrities(envelope):
            decoy = integrity.get("decoy")
            if isinstance(decoy, dict):
                return int(decoy.get("from_web_count") or 0)
        return 0

    # Optional local Google Maps diagnostic cross-check (when maps_sites or local_maps_check supplied).
    maps_view: dict[str, Any] | None = None
    effective_maps_sites: list[str] | None = list(maps_sites) if maps_sites is not None else None
    if local_maps_check and effective_maps_sites is None and resolve:
        maps_est = float(estimate_cost("maps", tasks=1, depth=20)["estimated_cost_usd"] or 0.002)
        maps_opts = dict(request_options)
        can_run_maps = True
        if maps_opts.get("max_cost_usd") is not None:
            rem = round(_money(maps_opts["max_cost_usd"], "max_cost_usd") - spent_usd, 6)
            if rem < maps_est:
                can_run_maps = False
                budget_exhausted = True
            else:
                maps_opts["max_cost_usd"] = rem
                maps_opts["estimated_cost_usd"] = maps_est
        if can_run_maps:
            maps_task: dict[str, Any] = {"keyword": keyword, "language_code": language_code, "depth": 20}
            if location_coordinate is not None:
                maps_task["location_coordinate"] = location_coordinate
            elif location_name is not None:
                maps_task["location_name"] = location_name
            else:
                maps_task["location_code"] = 2840 if location_code is None else location_code
            m_t0 = _time.perf_counter()
            try:
                maps_resp = api_request(route_for("maps")["path"], [maps_task], **maps_opts)
                m_lat = round((_time.perf_counter() - m_t0) * 1000.0, 1)
                spent_usd = round(spent_usd + _step_spend(maps_resp, maps_est), 6)
                m_keys: list[str] = []
                for mt in maps_resp.get("tasks") or []:
                    for mr in (mt.get("result") or []) if isinstance(mt, dict) else []:
                        for mit in (mr.get("items") or []) if isinstance(mr, dict) else []:
                            if isinstance(mit, dict):
                                mk = site_key(mit.get("domain") or mit.get("url"))
                                if mk and mk not in m_keys:
                                    m_keys.append(mk)
                effective_maps_sites = m_keys
                maps_view = {
                    "ok": True,
                    "sites_count": len(m_keys),
                    "cost_usd": float(maps_resp.get("cost") or 0.0),
                    "latency_ms": m_lat,
                }
            except ApiError as exc:
                maps_view = {"ok": False, "error": type(exc).__name__, "cost_usd": 0.0, "latency_ms": 0.0}
        else:
            maps_view = {"ok": False, "error": "max_cost_usd_insufficient_for_maps_check", "cost_usd": 0.0}

    # Fetch independent search view once for every protected pull (both from_web == 0 and from_web > 0).
    ind_view: dict[str, Any] | None = None
    if resolve:
        ind_view = fetch_independent_view(
            keyword,
            location_name=location_name,
            country=country,
            independent_sites=independent_sites,
            independent_items=independent_items,
            consensus_provider=consensus_provider,
            timeout=min(30.0, float(request_options["timeout"])) if request_options.get("timeout") else 30.0,
        )

    def _apply_truth_gate(envelope: dict[str, Any]) -> dict[str, Any] | None:
        """Evaluate independent consensus + Maps diagnostic against `envelope` and update decoy signals."""
        if not ind_view or not ind_view.get("ok"):
            if effective_maps_sites is not None:
                for t in envelope.get("tasks") or []:
                    if not isinstance(t, dict):
                        continue
                    t_data = t.get("data") if isinstance(t.get("data"), dict) else None
                    for res_obj in t.get("result") or []:
                        if isinstance(res_obj, dict) and isinstance(res_obj.get("serp_integrity"), dict):
                            apply_decoy_assessment(
                                res_obj["serp_integrity"],
                                assess_decoy_signals(
                                    res_obj,
                                    task_data=t_data,
                                    incumbent_sites=incumbent_sites,
                                    maps_sites=effective_maps_sites,
                                ),
                            )
            return None
        first_blk = _serp_first_block(envelope)
        if first_blk is None:
            return None
        dfs_top10 = organic_site_keys(first_blk, limit=10)
        fw = _from_web_count(envelope)
        cons = evaluate_independent_consensus(
            dfs_top10,
            ind_view["sites"],
            from_web_count=fw,
            thresholds=consensus_thresholds,
        )
        for t in envelope.get("tasks") or []:
            if not isinstance(t, dict):
                continue
            t_data = t.get("data") if isinstance(t.get("data"), dict) else None
            for res_obj in t.get("result") or []:
                if isinstance(res_obj, dict) and isinstance(res_obj.get("serp_integrity"), dict):
                    blk_top10 = organic_site_keys(res_obj, limit=10)
                    blk_fw = int(((res_obj["serp_integrity"].get("decoy") or {}).get("from_web_count")) or 0)
                    blk_cons = (
                        cons
                        if res_obj is first_blk
                        else evaluate_independent_consensus(
                            blk_top10, ind_view["sites"], from_web_count=blk_fw, thresholds=consensus_thresholds
                        )
                    )
                    apply_decoy_assessment(
                        res_obj["serp_integrity"],
                        assess_decoy_signals(
                            res_obj,
                            task_data=t_data,
                            incumbent_sites=incumbent_sites,
                            independent_sites=ind_view["sites"],
                            maps_sites=effective_maps_sites,
                            consensus_result=blk_cons,
                        ),
                        independent_sites=ind_view["sites"],
                    )
        attempts[-1]["status"] = _serp_status(envelope)
        return cons

    consensus = _apply_truth_gate(result)

    attempt_ids = [tid for a in attempts for tid in a["task_ids"]]
    retries_used = 0
    previous_top10: list[str] | None = None
    while not bulk_research and _serp_status(result) in _DECOY_STATUSES and retries_used < max_poison_retries:
        status_before = _serp_status(result)
        retry_task = dict(task)
        if status_before == "suspect_decoy":
            retry_task["resolve_poisoned_results"] = True
        if "location_coordinate" in retry_task:
            retry_task.pop("location_coordinate", None)
            if location_name is not None:
                retry_task["location_name"] = location_name
            else:
                retry_task["location_code"] = 2840 if location_code is None else location_code
        step_est = _step_estimate(retry_task.get("resolve_poisoned_results") is True)
        retry_opts = dict(request_options)
        if retry_opts.get("max_cost_usd") is not None:
            remaining_max = round(_money(retry_opts["max_cost_usd"], "max_cost_usd") - spent_usd, 6)
            if remaining_max < step_est:
                budget_exhausted = True
                break
            retry_opts["max_cost_usd"] = remaining_max
            retry_opts["estimated_cost_usd"] = step_est
        retries_used += 1
        block = _serp_first_block(result)
        previous_top10 = organic_site_keys(block, limit=10) if block else None
        result = _run(retry_task, retry_opts, status_before)
        spent_usd = round(spent_usd + _step_spend(result, step_est), 6)
        attempt_ids.extend(attempts[-1]["task_ids"])
        consensus = _apply_truth_gate(result)
        new_block = _serp_first_block(result)
        current_top10 = organic_site_keys(new_block, limit=10) if new_block else None
        if (
            previous_top10
            and current_top10 == previous_top10
            and _serp_status(result) == "suspect_decoy"
            and all(
                ((integ.get("decoy") or {}).get("fired") == ["independent_consensus"])
                for integ in _serp_integrities(result)
            )
        ):
            break

    # Optional legacy second-pull stability check when verify_no_swap=True (additional telemetry;
    # independent consensus remains mandatory for verified=True).
    second_pull_info: dict[str, Any] | None = None
    if verify_no_swap and resolve and _serp_status(result) == "clean" and _provider_resolve(result) != "resolved":
        verify_task = dict(task)
        verify_task["resolve_poisoned_results"] = True
        if "location_coordinate" in verify_task:
            verify_task.pop("location_coordinate", None)
            if location_name is not None:
                verify_task["location_name"] = location_name
            else:
                verify_task["location_code"] = 2840 if location_code is None else location_code
        step_est = _step_estimate(True)
        verify_opts = dict(request_options)
        affordable = True
        if verify_opts.get("max_cost_usd") is not None:
            remaining_max = round(_money(verify_opts["max_cost_usd"], "max_cost_usd") - spent_usd, 6)
            if remaining_max < step_est:
                affordable = False
                budget_exhausted = True
            else:
                verify_opts["max_cost_usd"] = remaining_max
                verify_opts["estimated_cost_usd"] = step_est
        if not affordable:
            second_pull_info = {"status": "failed", "reason": "max_cost_usd_insufficient_for_second_pull"}
        else:
            first_block = _serp_first_block(result)
            first_top = organic_site_keys(first_block, limit=10) if first_block else []
            candidate = _run(verify_task, verify_opts, "verify_no_swap")
            spent_usd = round(spent_usd + _step_spend(candidate, step_est), 6)
            attempt_ids.extend(attempts[-1]["task_ids"])
            cand_block = _serp_first_block(candidate)
            cand_top = organic_site_keys(cand_block, limit=10) if cand_block else []
            ov = overlap_ratio(first_top, cand_top)
            cand_status = _serp_status(candidate)
            if cand_block is None or not cand_top:
                second_pull_info = {"status": "verify_failed", "overlap": None}
            else:
                stable = ov is not None and ov > DECOY_THRESHOLDS["pull_overlap_max"]
                if stable and cand_status == "clean":
                    second_pull_info = {"status": "stable", "overlap": ov}
                else:
                    second_pull_info = {
                        "status": "unstable" if not stable else "verify_pull_suspect",
                        "overlap": ov,
                    }
                for t in result.get("tasks") or []:
                    if not isinstance(t, dict):
                        continue
                    t_data = t.get("data") if isinstance(t.get("data"), dict) else None
                    for res_obj in t.get("result") or []:
                        if not isinstance(res_obj, dict) or not isinstance(res_obj.get("serp_integrity"), dict):
                            continue
                        decoy = assess_decoy_signals(
                            res_obj,
                            task_data=t_data,
                            second_pull_sites=cand_top,
                            incumbent_sites=incumbent_sites,
                            independent_sites=ind_view["sites"] if (ind_view and ind_view.get("ok")) else None,
                            maps_sites=effective_maps_sites,
                            consensus_result=consensus,
                        )
                        if cand_status in _DECOY_STATUSES and not decoy.get("suspect"):
                            decoy["suspect"] = True
                            decoy["fired"] = list(decoy.get("fired") or []) + ["verify_pull_suspect"]
                            decoy["reasons"] = list(decoy.get("reasons") or []) + [
                                f"Verification pull (resolve, no swap) was itself {cand_status}"
                            ]
                        apply_decoy_assessment(
                            res_obj["serp_integrity"],
                            decoy,
                            independent_sites=ind_view["sites"] if (ind_view and ind_view.get("ok")) else None,
                        )
                attempts[-1]["status"] = _serp_status(result)

    # Decide final Truth Gate verification status (and try AIO-corroborated independent repair if needed).
    verification: dict[str, Any]
    repaired_from_independent = False
    if not attempts[-1]["resolve_poisoned_results"]:
        verification = {"status": "resolve_off", "consensus_passed": False}
        if bulk_research:
            verification["caller_class"] = "bulk_research"
    elif second_pull_info and second_pull_info.get("status") in ("failed", "verify_failed", "unstable", "verify_pull_suspect"):
        verification = {
            **second_pull_info,
            "consensus_passed": False,
            "provider": ind_view.get("provider") if ind_view else None,
        }
    elif not ind_view or not ind_view.get("ok"):
        verification = {
            "status": "independent_unavailable",
            "consensus_passed": False,
            "provider": ind_view.get("provider") if ind_view else "none",
            "reason": (ind_view or {}).get("error") or "independent view unavailable",
            "latency_ms": (ind_view or {}).get("latency_ms", 0.0),
            "credits_estimated": (ind_view or {}).get("credits_estimated", 0),
        }
    elif consensus and consensus.get("passed") is True and _serp_status(result) == "clean":
        verification = {
            "status": "repaired_on_repull" if retries_used > 0 else "independent_consensus",
            "consensus_passed": True,
            "provider": ind_view.get("provider"),
            "consensus": consensus,
            "latency_ms": ind_view.get("latency_ms", 0.0),
            "credits_estimated": ind_view.get("credits_estimated", 0),
        }
        if second_pull_info:
            verification["second_pull"] = second_pull_info
    else:
        # Consensus disagreed or block is suspect: attempt AIO-corroborated repair from independent items.
        first_blk = _serp_first_block(result)
        repair = (
            try_aio_corroborated_repair(first_blk, ind_view, thresholds=consensus_thresholds)
            if first_blk is not None
            else {"repaired": False, "reason": "no_result_block"}
        )
        if repair.get("repaired") and first_blk is not None:
            repaired_from_independent = True
            new_top10 = organic_site_keys(first_blk, limit=10)
            new_cons = evaluate_independent_consensus(
                new_top10,
                ind_view["sites"],
                from_web_count=0,
                thresholds=consensus_thresholds,
            )
            t_data = None
            for t in result.get("tasks") or []:
                if isinstance(t, dict) and isinstance(t.get("data"), dict):
                    t_data = t["data"]
                    break
            new_decoy = assess_decoy_signals(
                first_blk,
                task_data=t_data,
                incumbent_sites=incumbent_sites,
                independent_sites=ind_view["sites"],
                maps_sites=effective_maps_sites,
                consensus_result=new_cons,
            )
            fresh = assess_serp_integrity(first_blk, task_data=t_data)
            integ = first_blk.get("serp_integrity")
            if isinstance(integ, dict):
                integ.clear()
                integ.update(fresh)
            else:
                integ = fresh
                first_blk["serp_integrity"] = integ
            integ["repaired_from_dfs_top10"] = repair["original_dfs_top10"]
            integ["repair"] = repair
            apply_decoy_assessment(integ, new_decoy, independent_sites=ind_view["sites"])
            consensus = new_cons
            verification = {
                "status": "repaired_from_independent",
                "consensus_passed": bool(new_cons.get("passed")),
                "provider": ind_view.get("provider"),
                "consensus": new_cons,
                "repair": repair,
                "latency_ms": ind_view.get("latency_ms", 0.0),
                "credits_estimated": ind_view.get("credits_estimated", 0),
            }
        else:
            verification = {
                "status": "consensus_disagreed",
                "consensus_passed": False,
                "provider": ind_view.get("provider"),
                "consensus": consensus,
                "repair_attempt": repair,
                "reason": "; ".join((consensus or {}).get("reasons") or []) or "independent consensus disagreed",
                "latency_ms": ind_view.get("latency_ms", 0.0),
                "credits_estimated": ind_view.get("credits_estimated", 0),
            }

    labs_items: list[dict[str, Any]] | None = None
    if labs_fallback and (
        _serp_status(result) in _DECOY_STATUSES
        or any(
            isinstance(r, dict) and (r.get("serp_integrity") or {}).get("goto_wrapped_count", 0) > 0
            for t in (result.get("tasks") or [])
            if isinstance(t, dict)
            for r in (t.get("result") or [])
        )
    ):
        labs_opts = dict(request_options)
        can_run_labs = True
        if labs_opts.get("max_cost_usd") is not None:
            remaining_max = round(_money(labs_opts["max_cost_usd"], "max_cost_usd") - spent_usd, 6)
            if remaining_max < labs_floor:
                budget_exhausted = True
                can_run_labs = False
            else:
                labs_opts["max_cost_usd"] = remaining_max
                labs_opts["estimated_cost_usd"] = labs_floor
        elif labs_opts.get("estimated_cost_usd") is not None:
            labs_opts["estimated_cost_usd"] = max(
                _money(labs_opts["estimated_cost_usd"], "estimated_cost_usd"),
                labs_floor,
            )
        if can_run_labs:
            comp_resp = competitors(
                [keyword],
                location_code=2840 if location_code is None else location_code,
                language_code=language_code,
                **labs_opts,
            )
            spent_usd = round(spent_usd + _step_spend(comp_resp, labs_floor), 6)
            labs_items = []
            for t in comp_resp.get("tasks") or []:
                if isinstance(t, dict):
                    for r in t.get("result") or []:
                        if isinstance(r, dict) and isinstance(r.get("items"), list):
                            labs_items.extend(i for i in r["items"] if isinstance(i, dict))

    final_block = _serp_first_block(result)
    attempt_ids = [tid for a in attempts for tid in a["task_ids"]]
    if retries_used > 0 or labs_items is not None or budget_exhausted:
        _attach_serp_retry_metadata(
            result,
            retry_attempts=retries_used,
            attempt_task_ids=attempt_ids,
            labs_competitors_items=labs_items,
            budget_exhausted=budget_exhausted,
        )
    final_status = _serp_status(result)
    maps_cost = float((maps_view or {}).get("cost_usd") or 0.0)
    maps_lat = float((maps_view or {}).get("latency_ms") or 0.0)
    ind_lat = float((ind_view or {}).get("latency_ms") or 0.0)
    total_cost = sum(a["cost_usd"] for a in attempts if isinstance(a.get("cost_usd"), (int, float))) + maps_cost
    total_latency = round(sum(a["latency_ms"] for a in attempts) + ind_lat + maps_lat, 1)
    repull_overlap = None
    if previous_top10 is not None and final_block is not None:
        current = organic_site_keys(final_block, limit=10)
        if previous_top10:
            repull_overlap = round(sum(1 for k in previous_top10 if k in set(current)) / len(previous_top10), 4)
    for integrity in _serp_integrities(result):
        integrity["resolve_poisoned_results"] = attempts[-1]["resolve_poisoned_results"]
        integrity["cost_usd_total"] = round(total_cost, 6)
        integrity["latency_ms_total"] = total_latency
        if repull_overlap is not None:
            integrity["repull_top10_overlap"] = repull_overlap
        integrity["verification"] = verification
        integrity.pop("unverified", None)
        if final_status in _DECOY_STATUSES:
            integrity["unresolved"] = True
            if integrity.get("status") == "suspect_decoy":
                integrity["detected_status"] = "suspect_decoy"
                integrity["status"] = "unverified_decoy"
        stamp_verified(integrity, verification=verification, unprotected=not attempts[-1]["resolve_poisoned_results"])
        if repaired_from_independent and integrity.get("verified"):
            integrity.pop("unresolved", None)
    blocks = _serp_integrities(result)
    verified = bool(blocks) and all(b.get("verified") is True for b in blocks)
    verified_basis = blocks[0].get("verified_basis") if (verified and blocks) else None
    final_status = _serp_status(result) if blocks else "no_organic_result"
    result["legends_serp"] = {
        "caller_class": "bulk_research" if bulk_research else "client_dossier",
        "resolve_poisoned_results_default": resolve,
        "integrity": "protected" if attempts[-1]["resolve_poisoned_results"] else "unprotected",
        "verified": verified,
        "verified_basis": verified_basis,
        "verification": verification,
        "truth_gate": {
            "provider": (ind_view or {}).get("provider") or ("none" if not resolve else "firecrawl_search"),
            "independent_ok": bool((ind_view or {}).get("ok")),
            "consensus": consensus,
            "repaired": bool(repaired_from_independent or (verified and retries_used > 0)),
            "repaired_from_independent": repaired_from_independent,
            "latency_ms": ind_lat,
            "credits_estimated": int((ind_view or {}).get("credits_estimated") or 0),
            "maps_check": maps_view,
        },
        "attempts": attempts,
        "final_status": final_status,
        "cost_usd_total": round(total_cost, 6),
        "cost_scope": "provider-reported DataForSEO SERP/Maps cost (Firecrawl credits tracked in truth_gate.credits_estimated)",
        "latency_ms_total": total_latency,
        "budget_exhausted": budget_exhausted,
    }
    if op_mult > 1:
        result["legends_serp"]["operator_cost_multiplier"] = op_mult
    if not verified and resolve and not allow_unverified:
        raise UnverifiedSerpError(
            f"Organic SERP verification failed ({final_status}); inspect UnverifiedSerpError.response "
            "or pass allow_unverified=True.",
            response=result,
            request_may_have_completed=True,
        )
    return result


def serp_bulk(
    keywords: list[str] | tuple[str, ...],
    *,
    mode: str = "queue",
    location_code: int | None = 2840,
    location_name: str | None = None,
    location_coordinate: str | None = None,
    language_code: str = "en",
    depth: int = 10,
    device: str | None = None,
    os: str | None = None,
    priority: int = 1,
    resolve_goto_urls: bool = False,
    tag: str | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """Submit bulk/research Google organic SERP tasks with explicit resolve_poisoned_results=False.

    Designed for bulk research workloads that intentionally opt out of DataForSEO's
    resolve_poisoned_results surcharge (enabled by default from Dec 21). Paid client
    and dossier reports should use ``serp()`` instead.

    mode="queue" posts up to 100 tasks to ``/serp/google/organic/task_post``.
    mode="live" posts exactly 1 task to ``/serp/google/organic/live/advanced``.
    """
    if "bulk_research" in request_options:
        if request_options["bulk_research"] is not True:
            raise ValueError("serp_bulk always runs with bulk_research=True; use serp() for protected pulls.")
        request_options = dict(request_options)
        request_options.pop("bulk_research", None)
    if mode not in ("queue", "live"):
        raise ValueError("mode must be 'queue' or 'live'")
    if isinstance(keywords, (str, bytes)) or not isinstance(keywords, (list, tuple)) or not keywords:
        raise RouteError("keywords must be a nonempty list of nonempty strings.")
    cleaned: list[str] = []
    for kw in keywords:
        if not isinstance(kw, str) or not kw.strip():
            raise RouteError("keywords must be a nonempty list of nonempty strings.")
        cleaned.append(kw)
    if mode == "live" and len(cleaned) != 1:
        raise RouteError("Live bulk SERP requests accept exactly one keyword per call.")
    if mode == "queue" and len(cleaned) > 100:
        raise RouteError("Queued bulk SERP requests accept at most 100 keywords per call.")
    max_depth = 200 if mode == "live" else 700
    if type(depth) is not int or depth < 1 or depth > max_depth:
        raise ValueError(f"depth must be an integer between 1 and {max_depth}")
    if mode == "queue" and (type(priority) is not int or priority not in (1, 2)):
        raise ValueError("priority must be 1 or 2 for queue mode")
    if type(resolve_goto_urls) is not bool:
        raise ValueError("resolve_goto_urls must be a boolean")
    valid_tag = _validate_tag(tag) if tag is not None else None
    tasks: list[dict[str, Any]] = []
    for kw in cleaned:
        task: dict[str, Any] = {
            "keyword": kw,
            "language_code": language_code,
            "depth": depth,
            "resolve_poisoned_results": False,
        }
        if location_coordinate is not None:
            task["location_coordinate"] = location_coordinate
        elif location_name is not None:
            task["location_name"] = location_name
        else:
            task["location_code"] = 2840 if location_code is None else location_code
        if device is not None:
            task["device"] = device
        if os is not None:
            task["os"] = os
        if mode == "queue":
            task["priority"] = priority
        if resolve_goto_urls:
            task["resolve_goto_urls"] = True
        if valid_tag is not None:
            task["tag"] = valid_tag
        tasks.append(task)
    route_name = "serp-task-post" if mode == "queue" else "serp"
    return api_request(route_for(route_name)["path"], tasks, bulk_research=True, **request_options)


def demand(keywords: list[str], *, location_code: int = 2840,
           language_code: str = "en", **request_options: Any) -> dict[str, Any]:
    """One keyword overview task; request_options are api_request keywords."""
    if not isinstance(keywords, list) or not keywords or any(not isinstance(k, str) or not k for k in keywords):
        raise RouteError("keywords must be a nonempty list of strings.")
    return api_request(route_for("demand")["path"], [{"keywords": keywords,
                       "location_code": location_code, "language_code": language_code}], **request_options)


def competitors(
    keywords: list[str],
    *,
    location_code: int = 2840,
    language_code: str = "en",
    limit: int = 20,
    filters: list[Any] | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One DataForSEO Labs SERP competitors live task across a keyword list."""
    if not isinstance(keywords, list) or not keywords or any(not isinstance(k, str) or not k for k in keywords):
        raise RouteError("keywords must be a nonempty list of strings.")
    if type(limit) is not int or limit < 1 or limit > 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    task: dict[str, Any] = {
        "keywords": keywords, "location_code": location_code, "language_code": language_code, "limit": limit,
    }
    if filters is not None:
        if not isinstance(filters, list) or not filters:
            raise RouteError("filters must be a nonempty list when supplied.")
        task["filters"] = filters
    return api_request(route_for("competitors")["path"], [task], **request_options)


def _normalize_target_domain(target: str) -> str:
    from .serp_integrity import _HOST_RE

    if not isinstance(target, str) or not target.strip():
        raise RouteError("target domain must be a nonempty string.")
    cleaned = target.strip()
    if any(ch.isspace() for ch in cleaned):
        raise RouteError("target must be a valid domain name.")
    if "://" in cleaned:
        parsed = urlsplit(cleaned)
        if parsed.scheme.lower() not in ("http", "https"):
            raise RouteError("target must be a valid domain name.")
        if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
            raise RouteError("target must be a valid domain name.")
        if ":" in parsed.netloc:
            parts = parsed.netloc.split(":")
            if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or not 1 <= int(parts[1]) <= 65535:
                raise RouteError("target must be a valid domain name.")
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    else:
        if any(ch in cleaned for ch in ("?", "#", "@")):
            raise RouteError("target must be a valid domain name.")
        host_part = cleaned.split("/", 1)[0]
        if ":" in host_part:
            parts = host_part.split(":")
            if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or not 1 <= int(parts[1]) <= 65535:
                raise RouteError("target must be a valid domain name.")
            host_part = parts[0]
        host = host_part.strip().lower().rstrip(".")
    host = host.removeprefix("www.")
    if not host or len(host) > 253 or not _HOST_RE.match(host):
        raise RouteError("target must be a valid domain name.")
    return host


def ranked_keywords(
    target: str,
    *,
    location_code: int = 2840,
    language_code: str = "en",
    limit: int = 100,
    filters: list[Any] | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One DataForSEO Labs ranked keywords live task for a target domain."""
    domain = _normalize_target_domain(target)
    if type(limit) is not int or limit < 1 or limit > 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    task: dict[str, Any] = {
        "target": domain, "location_code": location_code, "language_code": language_code, "limit": limit,
    }
    if filters is not None:
        if not isinstance(filters, list) or not filters:
            raise RouteError("filters must be a nonempty list when supplied.")
        task["filters"] = filters
    return api_request(route_for("ranked-keywords")["path"], [task], **request_options)


def relevant_pages(
    target: str,
    *,
    location_code: int = 2840,
    language_code: str = "en",
    limit: int = 100,
    filters: list[Any] | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One DataForSEO Labs relevant pages live task for a target domain."""
    domain = _normalize_target_domain(target)
    if type(limit) is not int or limit < 1 or limit > 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    task: dict[str, Any] = {
        "target": domain, "location_code": location_code, "language_code": language_code, "limit": limit,
    }
    if filters is not None:
        if not isinstance(filters, list) or not filters:
            raise RouteError("filters must be a nonempty list when supplied.")
        task["filters"] = filters
    return api_request(route_for("relevant-pages")["path"], [task], **request_options)


def maps(keyword: str, *, location_coordinate: str, language_code: str = "en",
         depth: int = 100, **request_options: Any) -> dict[str, Any]:
    """One coordinate-pinned Google Maps live task."""
    if not isinstance(keyword, str) or not keyword.strip():
        raise RouteError("keyword must be a nonempty string.")
    if type(depth) is not int or depth < 1 or depth > 700:
        raise ValueError("depth must be an integer between 1 and 700")
    return api_request(route_for("maps")["path"], [{"keyword": keyword,
                       "location_coordinate": location_coordinate,
                       "language_code": language_code, "depth": depth}], **request_options)


def business(
    keyword: str | None = None,
    *,
    target: str | None = None,
    location_code: int | None = 2840,
    location_name: str | None = None,
    location_coordinate: str | None = None,
    language_code: str = "en",
    tag: str | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One Google Business Profile live task (accepts 'cid:<id>', 'place_id:<id>', or query)."""
    if keyword is not None and target is not None:
        raise RouteError("Specify either keyword or target, not both.")
    query = target if keyword is None else keyword
    if not isinstance(query, str) or not query.strip():
        raise RouteError("keyword must be a nonempty string.")
    task: dict[str, Any] = {"keyword": query, "language_code": language_code}
    if location_coordinate is not None:
        task["location_coordinate"] = location_coordinate
    elif location_name is not None:
        task["location_name"] = location_name
    elif location_code is not None:
        task["location_code"] = location_code
    if tag is not None:
        task["tag"] = tag
    return api_request(route_for("business")["path"], [task], **request_options)


def _validate_iso_date(value: Any, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        raise RouteError(f"{name} must be an ISO date in YYYY-MM-DD format.")
    cleaned = value.strip()
    try:
        datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError:
        raise RouteError(f"{name} is not a valid calendar date.") from None
    return cleaned


def _validate_tag(tag: Any) -> str:
    if not isinstance(tag, str) or not tag.strip() or len(tag) > 255:
        raise RouteError("tag must be a nonempty string of at most 255 characters.")
    return tag


def _validate_http_url(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        raise RouteError("url target must be a valid http(s) URL.")
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RouteError("url target must be a valid http(s) URL.")
    return cleaned


def _build_ai_mode_task(
    keyword: str,
    *,
    location_code: int | None = 2840,
    location_name: str | None = None,
    location_coordinate: str | None = None,
    language_code: str = "en",
    device: str | None = None,
    os: str | None = None,
    mode: str = "advanced",
    expand_citations: bool | None = None,
    calculate_rectangles: bool | None = None,
    tag: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(keyword, str) or not keyword.strip():
        raise RouteError("keyword must be a nonempty string.")
    if len(keyword) > 700:
        raise RouteError("Google AI Mode keyword must be at most 700 characters.")
    if not isinstance(mode, str) or mode.strip().lower() not in ("advanced", "html"):
        raise RouteError("mode must be 'advanced' or 'html'.")
    norm_mode = mode.strip().lower()
    if device is not None and device not in ("desktop", "mobile"):
        raise RouteError("device must be 'desktop' or 'mobile'.")
    if expand_citations is not None:
        if type(expand_citations) is not bool:
            raise ValueError("expand_citations must be a boolean or None")
        if norm_mode != "html":
            raise RouteError("expand_citations is only supported when mode='html'.")
    if calculate_rectangles is not None:
        if type(calculate_rectangles) is not bool:
            raise ValueError("calculate_rectangles must be a boolean or None")
        if norm_mode != "advanced":
            raise RouteError("calculate_rectangles is only supported when mode='advanced'.")
    if location_code is not None and (type(location_code) is not int or location_code < 1):
        raise ValueError("location_code must be a positive integer")
    if not isinstance(language_code, str) or not language_code.strip():
        raise RouteError("language_code must be a nonempty string.")
    task: dict[str, Any] = {"keyword": keyword, "language_code": language_code.strip()}
    if location_coordinate is not None:
        if not isinstance(location_coordinate, str) or not location_coordinate.strip():
            raise RouteError("location_coordinate must be a nonempty string.")
        task["location_coordinate"] = location_coordinate.strip()
    elif location_name is not None:
        if not isinstance(location_name, str) or not location_name.strip():
            raise RouteError("location_name must be a nonempty string.")
        task["location_name"] = location_name.strip()
    else:
        task["location_code"] = 2840 if location_code is None else location_code
    if device is not None:
        task["device"] = device
    if os is not None:
        task["os"] = os
    if expand_citations is not None:
        task["expand_citations"] = expand_citations
    if calculate_rectangles is not None:
        task["calculate_rectangles"] = calculate_rectangles
    if tag is not None:
        task["tag"] = _validate_tag(tag)
    route_name = "ai-mode" if norm_mode == "advanced" else "ai-mode-html"
    return route_name, task


def ai_mode(
    keyword: str,
    *,
    location_code: int | None = 2840,
    location_name: str | None = None,
    location_coordinate: str | None = None,
    language_code: str = "en",
    device: str | None = None,
    os: str | None = None,
    mode: str = "advanced",
    expand_citations: bool | None = None,
    calculate_rectangles: bool | None = None,
    tag: str | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One Google AI Mode live task (`mode='advanced'` or `mode='html'`)."""
    route_name, task = _build_ai_mode_task(
        keyword,
        location_code=location_code,
        location_name=location_name,
        location_coordinate=location_coordinate,
        language_code=language_code,
        device=device,
        os=os,
        mode=mode,
        expand_citations=expand_citations,
        calculate_rectangles=calculate_rectangles,
        tag=tag,
    )
    return api_request(route_for(route_name)["path"], [task], **request_options)


def _normalize_scraper_provider(provider: Any) -> str:
    if not isinstance(provider, str):
        raise RouteError("provider must be 'chatgpt' or 'gemini'.")
    cleaned = provider.strip().lower().replace("_", "")
    if cleaned == "chatgpt":
        return "chatgpt"
    if cleaned == "gemini":
        return "gemini"
    raise RouteError("provider must be 'chatgpt' or 'gemini'.")


def _build_llm_scraper_task(
    keyword: str,
    *,
    provider: str = "chatgpt",
    mode: str = "advanced",
    location_code: int | None = 2840,
    location_name: str | None = None,
    location_coordinate: str | None = None,
    language_code: str = "en",
    force_web_search: bool | None = None,
    expand_citations: bool | None = None,
    tag: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(keyword, str) or not keyword.strip():
        raise RouteError("keyword must be a nonempty string.")
    if len(keyword) > 2000:
        raise RouteError("LLM Scraper keyword must be at most 2000 characters.")
    norm_provider = _normalize_scraper_provider(provider)
    if not isinstance(mode, str) or mode.strip().lower() not in ("advanced", "html"):
        raise RouteError("mode must be 'advanced' or 'html'.")
    norm_mode = mode.strip().lower()
    if location_coordinate is not None and norm_provider != "gemini":
        raise RouteError("location_coordinate is only supported for provider='gemini'.")
    if force_web_search is not None:
        if type(force_web_search) is not bool:
            raise ValueError("force_web_search must be a boolean or None")
        if norm_provider != "chatgpt":
            raise RouteError("force_web_search is only supported for provider='chatgpt'.")
    if expand_citations is not None:
        if type(expand_citations) is not bool:
            raise ValueError("expand_citations must be a boolean or None")
        if norm_mode != "html":
            raise RouteError("expand_citations is only supported when mode='html'.")
    if location_code is not None and (type(location_code) is not int or location_code < 1):
        raise ValueError("location_code must be a positive integer")
    if not isinstance(language_code, str) or not language_code.strip():
        raise RouteError("language_code must be a nonempty string.")
    task: dict[str, Any] = {"keyword": keyword, "language_code": language_code.strip()}
    if location_coordinate is not None:
        if not isinstance(location_coordinate, str) or not location_coordinate.strip():
            raise RouteError("location_coordinate must be a nonempty string.")
        task["location_coordinate"] = location_coordinate.strip()
    elif location_name is not None:
        if not isinstance(location_name, str) or not location_name.strip():
            raise RouteError("location_name must be a nonempty string.")
        task["location_name"] = location_name.strip()
    else:
        task["location_code"] = 2840 if location_code is None else location_code
    if force_web_search is not None:
        task["force_web_search"] = force_web_search
    if expand_citations is not None:
        task["expand_citations"] = expand_citations
    if tag is not None:
        task["tag"] = _validate_tag(tag)
    suffix = "" if norm_mode == "advanced" else "-html"
    route_name = f"llm-scraper-{norm_provider}{suffix}"
    return route_name, task


def llm_scraper(
    keyword: str,
    *,
    provider: str = "chatgpt",
    mode: str = "advanced",
    location_code: int | None = 2840,
    location_name: str | None = None,
    location_coordinate: str | None = None,
    language_code: str = "en",
    force_web_search: bool | None = None,
    expand_citations: bool | None = None,
    tag: str | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One live AI Optimization LLM Scraper task (ChatGPT or Gemini; advanced or html)."""
    route_name, task = _build_llm_scraper_task(
        keyword,
        provider=provider,
        mode=mode,
        location_code=location_code,
        location_name=location_name,
        location_coordinate=location_coordinate,
        language_code=language_code,
        force_web_search=force_web_search,
        expand_citations=expand_citations,
        tag=tag,
    )
    return api_request(route_for(route_name)["path"], [task], **request_options)


def _normalize_response_provider(provider: Any) -> str:
    if not isinstance(provider, str):
        raise RouteError("provider must be one of chatgpt, claude, gemini, perplexity.")
    cleaned = provider.strip().lower().replace("_", "")
    if cleaned in LLM_RESPONSE_PROVIDERS:
        return cleaned
    raise RouteError("provider must be one of chatgpt, claude, gemini, perplexity.")


def _build_llm_responses_task(
    user_prompt: str,
    *,
    provider: str = "chatgpt",
    model_name: str,
    max_output_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    web_search: bool | None = None,
    force_web_search: bool | None = None,
    web_search_country_iso_code: str | None = None,
    web_search_city: str | None = None,
    system_message: str | None = None,
    message_chain: list[dict[str, Any]] | None = None,
    use_reasoning: bool | None = None,
    tag: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(user_prompt, str) or not user_prompt.strip():
        raise RouteError("user_prompt must be a nonempty string.")
    norm_provider = _normalize_response_provider(provider)
    if not isinstance(model_name, str) or not model_name.strip():
        raise RouteError("model_name must be a nonempty string (query llm-models-<provider> for valid ids).")
    task: dict[str, Any] = {"user_prompt": user_prompt, "model_name": model_name.strip()}
    if max_output_tokens is not None:
        if type(max_output_tokens) is not int or max_output_tokens < 1 or max_output_tokens > 4096:
            raise RouteError("max_output_tokens must be an integer between 1 and 4096.")
        task["max_output_tokens"] = max_output_tokens
    temp_ceilings = {"chatgpt": 2.0, "claude": 1.0, "gemini": 2.0, "perplexity": 1.9}
    if temperature is not None:
        temp_max = temp_ceilings[norm_provider]
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not math.isfinite(float(temperature))
            or not 0.0 <= float(temperature) <= temp_max
        ):
            raise RouteError(
                f"temperature for provider='{norm_provider}' must be a finite number between 0 and {temp_max:g}."
            )
        task["temperature"] = float(temperature)
    if top_p is not None:
        if (
            isinstance(top_p, bool)
            or not isinstance(top_p, (int, float))
            or not math.isfinite(float(top_p))
            or not 0.0 <= float(top_p) <= 1.0
        ):
            raise RouteError("top_p must be a finite number between 0 and 1.")
        task["top_p"] = float(top_p)
    if norm_provider in ("chatgpt", "claude") and temperature is not None and top_p is not None:
        raise RouteError(f"temperature and top_p cannot be combined for provider='{norm_provider}'.")
    if web_search is not None:
        if type(web_search) is not bool:
            raise ValueError("web_search must be a boolean or None")
        if norm_provider == "perplexity":
            raise RouteError("web_search is not accepted by provider='perplexity' (Perplexity always searches).")
        task["web_search"] = web_search
    if force_web_search is not None:
        if type(force_web_search) is not bool:
            raise ValueError("force_web_search must be a boolean or None")
        if norm_provider not in ("chatgpt", "claude"):
            raise RouteError("force_web_search is only supported for provider='chatgpt' or 'claude'.")
        task["force_web_search"] = force_web_search
    if web_search_country_iso_code is not None:
        if norm_provider == "gemini":
            raise RouteError("web_search_country_iso_code is not supported for provider='gemini'.")
        if not isinstance(web_search_country_iso_code, str) or not re.fullmatch(r"[A-Za-z]{2}", web_search_country_iso_code.strip()):
            raise RouteError("web_search_country_iso_code must be a 2-letter ASCII ISO code.")
        task["web_search_country_iso_code"] = web_search_country_iso_code.strip().upper()
    if web_search_city is not None:
        if norm_provider not in ("chatgpt", "claude"):
            raise RouteError("web_search_city is only supported for provider='chatgpt' or 'claude'.")
        if not isinstance(web_search_city, str) or not web_search_city.strip():
            raise RouteError("web_search_city must be a nonempty string.")
        task["web_search_city"] = web_search_city.strip()
    if norm_provider in ("chatgpt", "claude") and (
        force_web_search is True
        or web_search_country_iso_code is not None
        or web_search_city is not None
    ):
        if web_search is False:
            raise RouteError(
                f"web_search cannot be False when force_web_search, web_search_country_iso_code, "
                f"or web_search_city is set for provider='{norm_provider}'."
            )
        if web_search is None:
            task["web_search"] = True
    if use_reasoning is not None:
        if type(use_reasoning) is not bool:
            raise ValueError("use_reasoning must be a boolean or None")
        if norm_provider not in ("claude", "gemini"):
            raise RouteError("use_reasoning is only supported for provider='claude' or 'gemini'.")
        task["use_reasoning"] = use_reasoning
    if use_reasoning is True:
        if norm_provider == "claude":
            if temperature is not None:
                raise RouteError("temperature cannot be combined with use_reasoning=True for provider='claude'.")
            if top_p is not None:
                raise RouteError("top_p cannot be combined with use_reasoning=True for provider='claude'.")
            if force_web_search is True:
                raise RouteError("force_web_search=True cannot be combined with use_reasoning=True for provider='claude'.")
            if max_output_tokens is not None and max_output_tokens < 1025:
                raise RouteError("max_output_tokens must be at least 1025 when use_reasoning=True for provider='claude'.")
        elif norm_provider == "gemini":
            if max_output_tokens is not None and max_output_tokens < 1024:
                raise RouteError("max_output_tokens must be at least 1024 when use_reasoning=True for provider='gemini'.")
    if system_message is not None:
        if not isinstance(system_message, str) or not system_message.strip():
            raise RouteError("system_message must be a nonempty string.")
        task["system_message"] = system_message
    if message_chain is not None:
        if not isinstance(message_chain, list) or not message_chain or any(not isinstance(m, dict) for m in message_chain):
            raise RouteError("message_chain must be a nonempty list of message objects.")
        task["message_chain"] = message_chain
    if tag is not None:
        task["tag"] = _validate_tag(tag)
    return f"llm-responses-{norm_provider}", task


def llm_responses(
    user_prompt: str,
    *,
    provider: str = "chatgpt",
    model_name: str,
    max_output_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    web_search: bool | None = None,
    force_web_search: bool | None = None,
    web_search_country_iso_code: str | None = None,
    web_search_city: str | None = None,
    system_message: str | None = None,
    message_chain: list[dict[str, Any]] | None = None,
    use_reasoning: bool | None = None,
    tag: str | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One live AI Optimization LLM Responses task (ChatGPT, Claude, Gemini, or Perplexity)."""
    route_name, task = _build_llm_responses_task(
        user_prompt,
        provider=provider,
        model_name=model_name,
        max_output_tokens=max_output_tokens,
        temperature=temperature,
        top_p=top_p,
        web_search=web_search,
        force_web_search=force_web_search,
        web_search_country_iso_code=web_search_country_iso_code,
        web_search_city=web_search_city,
        system_message=system_message,
        message_chain=message_chain,
        use_reasoning=use_reasoning,
        tag=tag,
    )
    return api_request(route_for(route_name)["path"], [task], **request_options)


def _normalize_llm_mentions_entities(target: Any, target_type: str = "keyword") -> list[dict[str, Any]]:
    if target_type not in ("keyword", "domain", "url"):
        raise RouteError("target_type must be 'keyword', 'domain', or 'url'.")
    if isinstance(target, str):
        items: list[Any] = [target]
    elif isinstance(target, (list, tuple)) and target:
        items = list(target)
    else:
        raise RouteError("target must be a nonempty string or nonempty list of strings/entity objects.")
    entities: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str):
            val = item.strip()
            if not val:
                raise RouteError("target entries must be nonempty strings.")
            if target_type == "domain":
                entities.append({"domain": _normalize_target_domain(val)})
            elif target_type == "url":
                entities.append({"url": _validate_http_url(val)})
            else:
                entities.append({"keyword": val})
        elif isinstance(item, dict):
            ent = dict(item)
            present = [k for k in ("keyword", "domain", "url") if ent.get(k) is not None]
            if len(present) != 1:
                raise RouteError("Each target entity object must specify exactly one of keyword, domain, or url.")
            if "domain" in present:
                ent["domain"] = _normalize_target_domain(ent["domain"])
            elif "url" in present:
                ent["url"] = _validate_http_url(ent["url"])
            elif not isinstance(ent["keyword"], str) or not ent["keyword"].strip():
                raise RouteError("target keyword must be a nonempty string.")
            entities.append(ent)
        else:
            raise RouteError("target entries must be strings or entity dicts.")
    return entities


def _normalize_llm_mentions_multi_targets(target: Any, target_type: str = "keyword") -> list[dict[str, Any]]:
    if isinstance(target, dict) and target:
        out: list[dict[str, Any]] = []
        for key, val in target.items():
            if not isinstance(key, str) or not key.strip():
                raise RouteError("multi-target keys must be nonempty strings.")
            out.append({"key": key.strip(), "target": _normalize_llm_mentions_entities(val, target_type)})
        return out
    if isinstance(target, (list, tuple)) and target:
        out = []
        seen_keys: set[str] = set()
        for idx, item in enumerate(target):
            if isinstance(item, dict) and "key" in item and "target" in item:
                key = item["key"]
                if not isinstance(key, str) or not key.strip():
                    raise RouteError("multi-target entries require a nonempty string 'key'.")
                norm_key = key.strip()
                if norm_key in seen_keys:
                    raise RouteError(f"Duplicate multi-target key: {norm_key}")
                seen_keys.add(norm_key)
                out.append({"key": norm_key, "target": _normalize_llm_mentions_entities(item["target"], target_type)})
            elif isinstance(item, str) and item.strip():
                raw = item.strip()
                slug = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_") or f"target_{idx + 1}"
                if slug in seen_keys:
                    slug = f"{slug}_{idx + 1}"
                seen_keys.add(slug)
                out.append({"key": slug, "target": _normalize_llm_mentions_entities(raw, target_type)})
            else:
                raise RouteError("multi-target entries must be strings or {'key': ..., 'target': [...]} objects.")
        return out
    raise RouteError("multi-target requires a nonempty list of targets or a mapping of key -> target.")


_LLM_MENTIONS_LINKS_SCOPE_ENDPOINTS = frozenset({
    "top-domains", "top-domains-lite", "top-pages", "top-pages-lite",
})
_LLM_MENTIONS_LIMIT_ENDPOINTS = frozenset({
    "search", "target-metrics-lite", "multi-target",
    "top-domains", "top-domains-lite", "top-pages", "top-pages-lite",
    "top-brands", "top-brands-lite", "top-brand-categories", "top-brand-categories-lite",
})
_LLM_MENTIONS_TIMESERIES_ENDPOINTS = frozenset({"timeseries-delta", "timeseries-new-lost"})


def _build_llm_mentions_task(
    target: Any,
    *,
    endpoint: str = "target-metrics-lite",
    target_type: str = "keyword",
    platform: str | None = None,
    location_code: int | None = 2840,
    location_name: str | None = None,
    language_code: str = "en",
    limit: int | None = None,
    offset: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    group_range: str | None = None,
    filters: list[Any] | None = None,
    initial_dataset_filters: list[Any] | None = None,
    order_by: list[str] | None = None,
    links_scope: str | None = None,
    internal_list_limit: int | None = None,
    tag: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise RouteError("endpoint must be a supported LLM Mentions endpoint key.")
    norm_ep = endpoint.strip().lower().replace("_", "-")
    if norm_ep not in LLM_MENTIONS_ENDPOINTS:
        raise RouteError(
            "Unsupported LLM Mentions endpoint. Choose one of: " + ", ".join(sorted(LLM_MENTIONS_ENDPOINTS))
        )
    route_name = LLM_MENTIONS_ENDPOINTS[norm_ep]
    if location_code is not None and (type(location_code) is not int or location_code < 1):
        raise ValueError("location_code must be a positive integer")
    if not isinstance(language_code, str) or not language_code.strip():
        raise RouteError("language_code must be a nonempty string.")
    task: dict[str, Any] = {"language_code": language_code.strip()}
    if location_name is not None:
        if not isinstance(location_name, str) or not location_name.strip():
            raise RouteError("location_name must be a nonempty string.")
        task["location_name"] = location_name.strip()
    elif location_code is not None:
        task["location_code"] = location_code
    if platform is not None:
        if not isinstance(platform, str):
            raise RouteError("platform must be 'google' or 'chat_gpt'.")
        norm_platform = "chat_gpt" if platform.strip().lower() in ("chat_gpt", "chatgpt") else platform.strip().lower()
        if norm_platform not in ("google", "chat_gpt"):
            raise RouteError("platform must be 'google' or 'chat_gpt'.")
        task["platform"] = norm_platform
    if norm_ep == "multi-target":
        task["targets"] = _normalize_llm_mentions_multi_targets(target, target_type)
    else:
        task["target"] = _normalize_llm_mentions_entities(target, target_type)
    if norm_ep in _LLM_MENTIONS_TIMESERIES_ENDPOINTS:
        if date_from is None or date_to is None or group_range is None:
            raise RouteError(f"endpoint='{norm_ep}' requires date_from, date_to, and group_range.")
        d_from = _validate_iso_date(date_from, "date_from")
        d_to = _validate_iso_date(date_to, "date_to")
        if d_from > d_to:
            raise RouteError("date_from must be on or before date_to.")
        if not isinstance(group_range, str) or group_range.strip().lower() not in ("day", "week", "month", "year"):
            raise RouteError("group_range must be one of day, week, month, year.")
        task["date_from"] = d_from
        task["date_to"] = d_to
        task["group_range"] = group_range.strip().lower()
    elif norm_ep == "historical":
        if group_range is not None:
            raise RouteError("group_range is not supported for endpoint='historical'.")
        d_from = _validate_iso_date(date_from, "date_from") if date_from is not None else None
        d_to = _validate_iso_date(date_to, "date_to") if date_to is not None else None
        if d_from and d_to and d_from > d_to:
            raise RouteError("date_from must be on or before date_to.")
        if d_from is not None:
            task["date_from"] = d_from
        if d_to is not None:
            task["date_to"] = d_to
    else:
        if date_from is not None or date_to is not None or group_range is not None:
            raise RouteError(f"date_from/date_to/group_range are not supported for endpoint='{norm_ep}'.")
    if links_scope is not None:
        if norm_ep not in _LLM_MENTIONS_LINKS_SCOPE_ENDPOINTS:
            raise RouteError(f"links_scope is not supported for endpoint='{norm_ep}'.")
        if not isinstance(links_scope, str) or links_scope.strip().lower() not in ("sources", "search_results"):
            raise RouteError("links_scope must be 'sources' or 'search_results'.")
        task["links_scope"] = links_scope.strip().lower()
    if limit is not None:
        if norm_ep not in _LLM_MENTIONS_LIMIT_ENDPOINTS:
            raise RouteError(f"limit is not supported for endpoint='{norm_ep}'.")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        task["limit"] = limit
    if offset is not None:
        if norm_ep not in _LLM_MENTIONS_LIMIT_ENDPOINTS:
            raise RouteError(f"offset is not supported for endpoint='{norm_ep}'.")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        task["offset"] = offset
    if internal_list_limit is not None:
        if norm_ep in _LLM_MENTIONS_TIMESERIES_ENDPOINTS or norm_ep in ("historical", "search", "target-metrics-lite"):
            raise RouteError(f"internal_list_limit is not supported for endpoint='{norm_ep}'.")
        if type(internal_list_limit) is not int or not 1 <= internal_list_limit <= 1000:
            raise ValueError("internal_list_limit must be an integer between 1 and 1000")
        task["internal_list_limit"] = internal_list_limit
    if filters is not None:
        if norm_ep in _LLM_MENTIONS_TIMESERIES_ENDPOINTS or norm_ep in ("historical", "target-metrics", "target-metrics-lite"):
            raise RouteError(f"filters is not supported for endpoint='{norm_ep}'.")
        if not isinstance(filters, list) or not filters:
            raise RouteError("filters must be a nonempty list when supplied.")
        task["filters"] = filters
    if initial_dataset_filters is not None:
        if norm_ep in _LLM_MENTIONS_TIMESERIES_ENDPOINTS or norm_ep in ("historical", "search"):
            raise RouteError(f"initial_dataset_filters is not supported for endpoint='{norm_ep}'.")
        if not isinstance(initial_dataset_filters, list) or not initial_dataset_filters:
            raise RouteError("initial_dataset_filters must be a nonempty list when supplied.")
        task["initial_dataset_filters"] = initial_dataset_filters
    if order_by is not None:
        if norm_ep not in _LLM_MENTIONS_LIMIT_ENDPOINTS:
            raise RouteError(f"order_by is not supported for endpoint='{norm_ep}'.")
        if not isinstance(order_by, list) or not order_by or any(not isinstance(o, str) or not o.strip() for o in order_by):
            raise RouteError("order_by must be a nonempty list of strings.")
        task["order_by"] = order_by
    if tag is not None:
        task["tag"] = _validate_tag(tag)
    return route_name, task


def llm_mentions(
    target: Any,
    *,
    endpoint: str = "target-metrics-lite",
    target_type: str = "keyword",
    platform: str | None = None,
    location_code: int | None = 2840,
    location_name: str | None = None,
    language_code: str = "en",
    limit: int | None = None,
    offset: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    group_range: str | None = None,
    filters: list[Any] | None = None,
    initial_dataset_filters: list[Any] | None = None,
    order_by: list[str] | None = None,
    links_scope: str | None = None,
    internal_list_limit: int | None = None,
    tag: str | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One live AI Optimization LLM Mentions task (all 15 full and _lite endpoints)."""
    route_name, task = _build_llm_mentions_task(
        target,
        endpoint=endpoint,
        target_type=target_type,
        platform=platform,
        location_code=location_code,
        location_name=location_name,
        language_code=language_code,
        limit=limit,
        offset=offset,
        date_from=date_from,
        date_to=date_to,
        group_range=group_range,
        filters=filters,
        initial_dataset_filters=initial_dataset_filters,
        order_by=order_by,
        links_scope=links_scope,
        internal_list_limit=internal_list_limit,
        tag=tag,
    )
    return api_request(route_for(route_name)["path"], [task], **request_options)


def _build_domain_technologies_task(target: str) -> tuple[str, dict[str, Any]]:
    return "domain-technologies", {"target": _normalize_target_domain(target)}


def domain_technologies(target: str, **request_options: Any) -> dict[str, Any]:
    """One Domain Analytics Technologies live lookup for a target domain."""
    route_name, task = _build_domain_technologies_task(target)
    return api_request(route_for(route_name)["path"], [task], **request_options)


def _build_content_analysis_task(
    keyword: str | None = None,
    *,
    endpoint: str = "summary",
    category_code: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_group: str | None = None,
    limit: int | None = None,
    page_type: list[str] | None = None,
    internal_list_limit: int | None = None,
    rank_scale: str | None = None,
    filters: list[Any] | None = None,
    initial_dataset_filters: list[Any] | None = None,
    tag: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise RouteError("endpoint must be a supported Content Analysis endpoint key.")
    norm_ep = endpoint.strip().lower().replace("_", "-")
    if norm_ep not in CONTENT_ANALYSIS_ENDPOINTS:
        raise RouteError(
            "Unsupported Content Analysis endpoint. Choose one of: " + ", ".join(sorted(CONTENT_ANALYSIS_ENDPOINTS))
        )
    route_name = CONTENT_ANALYSIS_ENDPOINTS[norm_ep]
    task: dict[str, Any] = {}
    if norm_ep == "category-trends":
        if keyword is not None:
            raise RouteError("keyword is not accepted for endpoint='category-trends'; supply category_code.")
        if type(category_code) is not int or category_code < 1:
            raise RouteError("endpoint='category-trends' requires a positive integer category_code.")
        task["category_code"] = category_code
    else:
        if category_code is not None:
            raise RouteError(f"category_code is only supported for endpoint='category-trends', not '{norm_ep}'.")
        if not isinstance(keyword, str) or not keyword.strip():
            raise RouteError(f"endpoint='{norm_ep}' requires a nonempty keyword.")
        task["keyword"] = keyword.strip()
    if norm_ep in ("phrase-trends", "category-trends"):
        if date_from is None:
            raise RouteError(f"endpoint='{norm_ep}' requires date_from in YYYY-MM-DD format.")
        d_from = _validate_iso_date(date_from, "date_from")
        task["date_from"] = d_from
        if date_to is not None:
            d_to = _validate_iso_date(date_to, "date_to")
            if d_from > d_to:
                raise RouteError("date_from must be on or before date_to.")
            task["date_to"] = d_to
        if date_group is not None:
            if not isinstance(date_group, str) or date_group.strip().lower() not in ("day", "week", "month"):
                raise RouteError("date_group must be one of day, week, month.")
            task["date_group"] = date_group.strip().lower()
    else:
        if date_from is not None or date_to is not None or date_group is not None:
            raise RouteError(f"date_from/date_to/date_group are only supported on trend endpoints, not '{norm_ep}'.")
    if limit is not None:
        if norm_ep != "search":
            raise RouteError(f"limit is only supported for endpoint='search', not '{norm_ep}'.")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        task["limit"] = limit
    if page_type is not None:
        if not isinstance(page_type, list) or not page_type or any(not isinstance(p, str) or not p.strip() for p in page_type):
            raise RouteError("page_type must be a nonempty list of strings.")
        task["page_type"] = page_type
    if internal_list_limit is not None:
        if norm_ep == "search":
            raise RouteError("internal_list_limit is not supported for endpoint='search'.")
        if type(internal_list_limit) is not int or not 1 <= internal_list_limit <= 1000:
            raise ValueError("internal_list_limit must be an integer between 1 and 1000")
        task["internal_list_limit"] = internal_list_limit
    if rank_scale is not None:
        if rank_scale not in ("one_hundred", "one_thousand"):
            raise RouteError("rank_scale must be 'one_hundred' or 'one_thousand'.")
        task["rank_scale"] = rank_scale
    if filters is not None:
        if norm_ep != "search":
            raise RouteError("filters is only supported for endpoint='search'; use initial_dataset_filters otherwise.")
        if not isinstance(filters, list) or not filters:
            raise RouteError("filters must be a nonempty list when supplied.")
        task["filters"] = filters
    if initial_dataset_filters is not None:
        if norm_ep == "search":
            raise RouteError("initial_dataset_filters is not supported for endpoint='search'; use filters instead.")
        if not isinstance(initial_dataset_filters, list) or not initial_dataset_filters:
            raise RouteError("initial_dataset_filters must be a nonempty list when supplied.")
        task["initial_dataset_filters"] = initial_dataset_filters
    if tag is not None:
        task["tag"] = _validate_tag(tag)
    return route_name, task


def content_analysis(
    keyword: str | None = None,
    *,
    endpoint: str = "summary",
    category_code: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_group: str | None = None,
    limit: int | None = None,
    page_type: list[str] | None = None,
    internal_list_limit: int | None = None,
    rank_scale: str | None = None,
    filters: list[Any] | None = None,
    initial_dataset_filters: list[Any] | None = None,
    tag: str | None = None,
    **request_options: Any,
) -> dict[str, Any]:
    """One live Content Analysis task (search, summary, sentiment, rating-distribution, phrase/category trends)."""
    route_name, task = _build_content_analysis_task(
        keyword,
        endpoint=endpoint,
        category_code=category_code,
        date_from=date_from,
        date_to=date_to,
        date_group=date_group,
        limit=limit,
        page_type=page_type,
        internal_list_limit=internal_list_limit,
        rank_scale=rank_scale,
        filters=filters,
        initial_dataset_filters=initial_dataset_filters,
        tag=tag,
    )
    return api_request(route_for(route_name)["path"], [task], **request_options)


def total_cost(responses: list[dict[str, Any]]) -> float:
    return round(sum(float(item.get("cost") or 0) for item in responses), 6)


def write_json(path: Path, payload: Any) -> None:
    target = _safe_local_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
