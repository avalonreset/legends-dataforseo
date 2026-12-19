"""Stage 4C Pass 1 regression tests for all 11 Carbon P1 audit findings (H-01..N-01)."""

from __future__ import annotations

import io
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from legends_dataforseo import (
    ApiError,
    CostLimitError,
    Credentials,
    RouteError,
    UnverifiedSerpError,
    api_request,
    cli,
    client,
    demand,
    evidence,
    firecrawl_search_view,
    llm_mentions,
    llm_responses,
    maps,
    output,
    response_summary,
    response_view,
    serp,
    serp_integrity,
    truth_gate,
    verify_serp_envelope,
    write_json,
)
from legends_dataforseo._json import strict_json_loads
from legends_dataforseo.output import ResponseFile
from legends_dataforseo.serp_integrity import INFORMATIONAL_QUERY_TOKENS, _collect_reference_sites

AUTH = Credentials("fixture-login", "fixture-password")
REAL = [
    "semrush.com", "link-assistant.com", "zapier.com", "ahrefs.com", "moz.com",
    "seranking.com", "nightwatch.io", "agencyanalytics.com", "reddit.com", "g2.com",
]
ALT_DECOY = [
    "alt-1.com", "alt-2.com", "alt-3.com", "alt-4.com", "alt-5.com",
    "alt-6.com", "alt-7.com", "alt-8.com", "alt-9.com", "alt-10.com",
]


def _serp_env(
    domains: list[str],
    *,
    keyword: str = "rank tracker tool",
    task_id: str = "t-1",
    cost: float = 0.004,
    checks: list[str] | None = None,
    aio_domains: list[str] | None = None,
    location_coordinate: str | None = None,
) -> dict:
    items: list[dict] = []
    if aio_domains:
        items.append({
            "type": "ai_overview",
            "items": [{
                "type": "ai_overview_element",
                "references": [{"domain": d, "url": f"https://{d}/ref"} for d in aio_domains],
            }],
        })
    for idx, dom in enumerate(domains, start=1):
        entry: dict = {
            "type": "organic",
            "rank_group": idx,
            "rank_absolute": idx,
            "domain": dom,
            "url": f"https://{dom}/page-{idx}",
            "title": f"Result {idx} ({dom})",
        }
        if checks is not None:
            entry["checks"] = list(checks)
        items.append(entry)
    task_data: dict = {"keyword": keyword, "resolve_poisoned_results": True}
    if location_coordinate is not None:
        task_data["location_coordinate"] = location_coordinate
    return {
        "status_code": 20000,
        "cost": cost,
        "tasks": [{
            "id": task_id,
            "status_code": 20000,
            "cost": cost,
            "data": task_data,
            "result": [{"keyword": keyword, "items": items}],
        }],
    }


def _mock_dfs(monkeypatch, responses: list[dict | bytes]):
    sent = []
    queue = list(responses)

    def _open(req, timeout):
        sent.append((req.full_url, json.loads(req.data.decode("utf-8")) if req.data else None))
        nxt = queue.pop(0)
        raw = nxt if isinstance(nxt, bytes) else json.dumps(nxt).encode("utf-8")
        return io.BytesIO(raw)

    monkeypatch.setattr(client, "_open", _open)
    monkeypatch.setattr(client, "_sleep", lambda s: None)
    return sent


# --- H-01: Pre-spend routes.json baseline cost floor across all paid POST routes ----------------

def test_h01_non_organic_route_floors_block_before_credentials_and_http(monkeypatch, capsys):
    for var in ("DATAFORSEO_LOGIN", "DATAFORSEO_USERNAME", "DATAFORSEO_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(client, "_windows_user_environment", lambda name: None)
    sent = _mock_dfs(monkeypatch, [])

    # llm-mentions ($0.10 floor) refuses before credentials/HTTP even when caller claims $0.02
    with pytest.raises(CostLimitError) as llm_err:
        llm_mentions(
            "python",
            endpoint="target-metrics-lite",
            platform="google",
            confirm=True,
            estimated_cost_usd=0.02,
            max_cost_usd=0.05,
        )
    assert llm_err.value.details["route"] == "llm-mentions-target-metrics-lite"
    assert llm_err.value.details["route_baseline_cost_usd"] == 0.1
    assert llm_err.value.details["caller_estimated_cost_usd"] == 0.02
    assert sent == []

    # CLI llm-mentions reproduces exact Stage 3 P1 command and exits 2 before credentials/HTTP
    assert cli.main([
        "llm-mentions", "python", "--endpoint", "target-metrics-lite", "--platform", "google",
        "--execute", "--estimated-cost-usd", "0.02", "--max-cost-usd", "0.05",
    ]) == 2
    cli_err = json.loads(capsys.readouterr().err)
    assert cli_err["error"] == "CostLimitError"
    assert cli_err["details"]["route_baseline_cost_usd"] == 0.1

    # whois-overview ($0.12 floor)
    with pytest.raises(CostLimitError) as whois_err:
        api_request(
            "/domain_analytics/whois/overview/live",
            [{}],
            confirm=True,
            estimated_cost_usd=0.02,
            max_cost_usd=0.10,
        )
    assert whois_err.value.details["route_baseline_cost_usd"] == 0.12

    # volume ($0.09 floor)
    with pytest.raises(CostLimitError) as vol_err:
        api_request(
            "/keywords_data/google_ads/search_volume/live",
            [{"keywords": ["python"]}],
            confirm=True,
            estimated_cost_usd=0.01,
            max_cost_usd=0.05,
        )
    assert vol_err.value.details["route_baseline_cost_usd"] == 0.09

    # llm-responses ($0.03 floor across providers)
    with pytest.raises(CostLimitError) as resp_err:
        llm_responses(
            "hello",
            provider="chatgpt",
            model_name="gpt-4o",
            confirm=True,
            estimated_cost_usd=0.01,
            max_cost_usd=0.02,
        )
    assert resp_err.value.details["route_baseline_cost_usd"] == 0.03

    # demand ($0.012 + $0.00012 * len(keywords)) -> 100 keywords = $0.024 floor
    with pytest.raises(CostLimitError) as dem_err:
        demand(
            [f"kw-{i}" for i in range(100)],
            confirm=True,
            estimated_cost_usd=0.015,
            max_cost_usd=0.02,
        )
    assert dem_err.value.details["route_baseline_cost_usd"] == 0.024

    # maps depth=200 ($0.002 * 2 = $0.004 floor)
    with pytest.raises(CostLimitError) as maps_err:
        maps(
            "coffee",
            location_coordinate="40.7128,-74.0060,15z",
            depth=200,
            confirm=True,
            estimated_cost_usd=0.002,
            max_cost_usd=0.003,
        )
    assert maps_err.value.details["route_baseline_cost_usd"] == 0.004

    # llm-mentions with explicit limit=50 enforces $0.15 floor
    with pytest.raises(CostLimitError) as lim_err:
        llm_mentions(
            "python",
            endpoint="target-metrics-lite",
            platform="google",
            limit=50,
            confirm=True,
            estimated_cost_usd=0.10,
            max_cost_usd=0.12,
        )
    assert lim_err.value.details["route_baseline_cost_usd"] == 0.15
    assert sent == []

    # CLI demand preview falls back to len(keywords) when limit is absent
    assert cli.main(["demand", "one", "two", "three", "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["baseline_cost_usd"] == 0.01236


# --- H-02: Strict JSON decoding, RecursionError, NaN/Infinity/1e500, UTF-8 BOM, iterative walkers ---

def test_h02_strict_json_bom_nonfinite_overflow_and_depth_limit(tmp_path):
    # UTF-8 BOM accepted cleanly
    bom_bytes = b"\xef\xbb\xbf" + b'{"status_code": 20000, "cost": 0.01}'
    assert strict_json_loads(bom_bytes) == {"status_code": 20000, "cost": 0.01}
    assert strict_json_loads("\ufeff" + '{"ok": true}') == {"ok": True}

    # NaN, Infinity, -Infinity, and 1e500/-1e500 float overflow rejected
    for bad in (b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}', b'{"x": 1e500}', b'{"x": -1e500}'):
        with pytest.raises(ValueError):
            strict_json_loads(bad)

    # Depth cap raises RecursionError deterministically regardless of C recursion limit
    deep = b"[" * 129 + b"]" * 129
    with pytest.raises(RecursionError):
        strict_json_loads(deep)
    deep_4kb = b"[" * 2000 + b"]" * 2000
    with pytest.raises(RecursionError):
        strict_json_loads(deep_4kb)

    # Depth 128 and brackets inside string literals succeed cleanly
    assert isinstance(strict_json_loads(b"[" * 128 + b"]" * 128), list)
    assert strict_json_loads('{"s": "' + "[" * 500 + '"}') == {"s": "[" * 500}

    # Unterminated string with 50,000 escaped quotes must remain strictly O(N) (< 1.0 s)
    import time as _time
    unterminated = '{"x": "' + (r'\"' * 50_000)
    t0 = _time.perf_counter()
    with pytest.raises(ValueError):
        strict_json_loads(unterminated)
    elapsed = _time.perf_counter() - t0
    assert elapsed < 1.0, f"strict_json_loads took {elapsed:.3f}s on 50k escaped quotes (expected < 1.0s)"

    # write_json refuses non-finite floats
    with pytest.raises(ValueError):
        write_json(tmp_path / "nan.json", {"cost": float("nan")})


def test_h02_firecrawl_deep_nested_json_preserves_paid_serp_envelope(monkeypatch, tmp_path, capsys):
    deep_4kb = b"[" * 2000 + b"]" * 2000
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test-key")
    monkeypatch.setattr(truth_gate, "_open_firecrawl", lambda req, timeout: io.BytesIO(deep_4kb))

    view = firecrawl_search_view("rank tracker tool")
    assert view["ok"] is False
    assert "RecursionError" in view["error"]

    # Paid DataForSEO envelope MUST NOT be lost when Firecrawl returns deeply nested JSON
    paid = _serp_env(REAL, task_id="paid-dfs-task-999", checks=["from_web"])
    _mock_dfs(monkeypatch, [paid])
    with pytest.raises(UnverifiedSerpError) as caught:
        serp(
            "rank tracker tool",
            max_poison_retries=0,
            credentials=AUTH,
            confirm=True,
            estimated_cost_usd=0.004,
            max_cost_usd=0.01,
        )
    assert caught.value.response["tasks"][0]["id"] == "paid-dfs-task-999"

    # CLI --output preserves the paid envelope on disk instead of unlinking it!
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fixture-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fixture-secret")
    _mock_dfs(monkeypatch, [paid])
    out_file = tmp_path / "paid_serp.json"
    rc = cli.main([
        "serp", "rank tracker tool", "--max-poison-retries", "0",
        "--execute", "--estimated-cost-usd", "0.004", "--max-cost-usd", "0.01",
        "--output", str(out_file),
    ])
    assert rc == 2
    capsys.readouterr()
    assert out_file.is_file()
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["tasks"][0]["id"] == "paid-dfs-task-999"


def test_h02_transport_cli_and_evidence_handle_bom_nan_and_deep_nesting(monkeypatch, tmp_path, capsys):
    # api_request accepts UTF-8 BOM responses
    bom_resp = b"\xef\xbb\xbf" + json.dumps({"status_code": 20000, "cost": 0, "tasks": []}).encode("utf-8")
    _mock_dfs(monkeypatch, [bom_resp])
    assert api_request("/appendix/status", credentials=AUTH)["status_code"] == 20000

    # api_request rejects NaN, 1e500, and deeply nested JSON cleanly as ApiError (never RecursionError)
    for bad in (
        b'{"status_code":20000,"cost":NaN,"tasks":[{"id":"t-nan","status_code":20000,"result":[]}]}',
        b'{"status_code":20000,"cost":1e500,"tasks":[]}',
        b"[" * 2000 + b"]" * 2000,
    ):
        _mock_dfs(monkeypatch, [bad])
        with pytest.raises(ApiError, match="invalid JSON"):
            api_request("/appendix/status", credentials=AUTH)

    # CLI view & call --body-file handle deeply nested and NaN JSON with exit code 2 (no traceback)
    deep_file = tmp_path / "deep.json"
    deep_file.write_bytes(b"[" * 2000 + b"]" * 2000)
    assert cli.main(["view", str(deep_file)]) == 2
    err_view = capsys.readouterr().err
    assert "Traceback" not in err_view and json.loads(err_view)["error"] == "RecursionError"

    assert cli.main(["call", "/serp/google/maps/task_post", "--body-file", str(deep_file)]) == 2
    assert "Traceback" not in capsys.readouterr().err

    nan_file = tmp_path / "nan.json"
    nan_file.write_bytes(b'{"status_code": 20000, "cost": NaN}')
    assert cli.main(["view", str(nan_file)]) == 2
    assert "Traceback" not in capsys.readouterr().err

    # evidence.inventory records corrupt deeply nested manifest without crashing; evidence.main exits 2
    bank = tmp_path / "bank"
    good_src = tmp_path / "good.json"
    good_src.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({
            "status_code": 20000,
            "cost": 0,
            "tasks": [{"id": "t-bom", "status_code": 20000, "cost": 0, "result": [{"items": []}]}],
        }).encode("utf-8")
    )
    good_pkg = evidence.export(
        good_src, bank, workspace="client-a", endpoint="/serp/google/organic/live/advanced",
        request=[{"keyword": "coffee"}], observed_at="2026-10-01T00:00:00Z",
    )
    assert evidence.verify(good_pkg)["tasks"][0]["id"] == "t-bom"

    bad_pkg = bank / "corrupt-nested"
    bad_pkg.mkdir()
    (bad_pkg / "manifest.json").write_bytes(b"[" * 2000 + b"]" * 2000)
    (bad_pkg / "response.json").write_bytes(b"{}")
    (bad_pkg / "README.md").write_bytes(b"# corrupt\n")

    inv = evidence.inventory(bank)
    assert inv["matches"] == 1
    assert inv["errors"] == [{"package": str(bad_pkg), "reason": "unreadable_or_invalid_manifest"}]

    assert evidence.main(["verify", str(bad_pkg)]) == 2
    ev_err = capsys.readouterr().err
    assert "Traceback" not in ev_err and json.loads(ev_err)["error"] == "EvidenceError"


def test_h02_iterative_collect_reference_sites_and_bounded_survive_deep_nesting():
    # 2500 levels deep exceeds default CPython recursion limit (1000)
    deep_ref: dict = {"references": [{"domain": "deep-authority.example", "url": "https://deep-authority.example/a"}]}
    for _ in range(2500):
        deep_ref = {"nested": [deep_ref]}
    found: list[str] = []
    _collect_reference_sites(deep_ref, found)
    assert found == ["deep-authority.example"]

    deep_list: dict = {"items": [1, 2, 3, 4, 5]}
    for _ in range(2500):
        deep_list = {"wrap": deep_list}
    omitted: dict[str, int] = {}
    bounded = output._bounded(deep_list, 2, "$", omitted)
    node = bounded
    for _ in range(2500):
        node = node["wrap"]
    assert node["items"] == [1, 2]
    assert list(omitted.values()) == [3]


# --- M-01: Zero leakage in UnverifiedSerpError, Firecrawl success=false, stderr, and --summary ---

def test_m01_zero_leakage_in_unverified_error_firecrawl_stderr_and_summary(monkeypatch, tmp_path, capsys):
    secret_kw = "secret-acquisition-target"
    partial_tok = "fc-SECRET...9999"
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-real-full-key")
    monkeypatch.setattr(
        truth_gate,
        "_open_firecrawl",
        lambda req, timeout: io.BytesIO(json.dumps({
            "success": False,
            "error": f"Invalid token {partial_tok} on query {secret_kw}",
        }).encode("utf-8")),
    )
    fc_view = firecrawl_search_view(secret_kw)
    assert fc_view["ok"] is False
    assert fc_view["error"] == "Firecrawl search reported success=false"
    assert partial_tok not in json.dumps(fc_view)
    assert secret_kw not in json.dumps(fc_view)

    # Custom callable provider error text is never echoed
    custom_view = truth_gate.fetch_independent_view(
        secret_kw,
        consensus_provider=lambda kw, **kw_args: {"ok": False, "error": f"leaked {partial_tok} {secret_kw}"},
    )
    assert custom_view["ok"] is False
    assert custom_view["error"] == "independent provider reported error"
    assert partial_tok not in json.dumps(custom_view) and secret_kw not in json.dumps(custom_view)

    # UnverifiedSerpError message omits private keyword, result domains, and partial tokens
    dfs_doms = ["secret-rank1-dom.com"] + REAL[1:]
    ind_doms = ["ind-rank1-dom.com"] + ALT_DECOY[1:]
    _mock_dfs(monkeypatch, [_serp_env(dfs_doms, keyword=secret_kw, checks=["from_web"])])
    with pytest.raises(UnverifiedSerpError) as caught:
        serp(
            secret_kw,
            max_poison_retries=0,
            independent_sites=ind_doms,
            credentials=AUTH,
            confirm=True,
            estimated_cost_usd=0.004,
            max_cost_usd=0.01,
        )
    msg = str(caught.value)
    assert "Organic SERP verification failed" in msg
    for leaked in (secret_kw, "secret-rank1-dom.com", "ind-rank1-dom.com", partial_tok):
        assert leaked not in msg
    # Full structured details remain preserved on .response
    assert caught.value.response["tasks"][0]["result"][0]["serp_integrity"]["verification"]["status"] == "consensus_disagreed"

    # CLI stderr and --summary stdout contain zero keywords, domains, or tokens
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fixture-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fixture-secret")
    _mock_dfs(monkeypatch, [_serp_env(dfs_doms, keyword=secret_kw, checks=["from_web"])])
    out_file = tmp_path / "unverified.json"
    rc = cli.main([
        "serp", secret_kw, "--max-poison-retries", "0",
        "--execute", "--estimated-cost-usd", "0.004", "--max-cost-usd", "0.01",
        "--summary", "--output", str(out_file),
    ])
    assert rc == 2
    cap = capsys.readouterr()
    combined = cap.out + cap.err
    for leaked in (secret_kw, "secret-rank1-dom.com", "ind-rank1-dom.com", partial_tok):
        assert leaked not in combined
    assert out_file.is_file()

    # Repaired SERP summary strips repaired_from_dfs_top10, repair, canary_hits, and reasons
    poisoned = _serp_env(["en.wikipedia.org", "secret-decoy-dom.com"] + ALT_DECOY[2:], keyword=secret_kw, aio_domains=REAL[:5])
    _mock_dfs(monkeypatch, [poisoned])
    ind_items = [{"rank": i, "url": f"https://{d}/p", "domain": d, "resolved_domain": d} for i, d in enumerate(REAL[:8], 1)]
    repaired_env = serp(
        secret_kw,
        max_poison_retries=0,
        independent_items=ind_items,
        credentials=AUTH,
        confirm=True,
        estimated_cost_usd=0.004,
        max_cost_usd=0.01,
    )
    summ_json = json.dumps(response_summary(repaired_env))
    for leaked in ("secret-decoy-dom.com", "repaired_from_dfs_top10", "original_dfs_top10", "en.wikipedia.org", secret_kw):
        assert leaked not in summ_json
    assert response_summary(repaired_env)["tasks"][0]["serp_integrity"]["verified"] is True


# --- M-02: Google organic 5x operator floor & udm=14 Web-mode guard bypasses --------------------

def test_m02_web_mode_plus_encoding_and_operator_search_param_as_params(monkeypatch):
    # All 4 audit PoCs + additional variants
    assert client._task_has_operator({"keyword": "seo", "search_param": "q=site:reddit.com"}) is True
    assert client._task_has_operator({"url": "https://www.google.com/search?q=seo&as_sitesearch=reddit.com"}) is True
    assert client._web_mode({"url": "https://www.google.com/search?q=seo&udm=+14"}) is True
    assert client._web_mode({"search_param": "udm+=+web"}) is True

    for op_task in (
        {"url": "https://www.google.com/search?q=seo&as_filetype=pdf"},
        {"search_param": "&as_sitesearch=reddit.com#frag"},
        {"search_param": "as_sitesearch%3Dreddit.com"},
        {"search_param": "as_epq=inurl:blog"},
        {"search_param": "as_oq=intitle:guide"},
        {"search_param": "as_eq=site:spam.com"},
        {"url": "https://www.google.com/search?q=seo&AS_SITESEARCH=reddit.com"},
    ):
        assert client._task_has_operator(op_task) is True, op_task

    for benign_op in (
        {"keyword": "seo", "search_param": "tbs=qdr:m"},
        {"url": "https://www.google.com/search?q=seo&as_sitesearch="},
        {"url": "https://www.google.com/search"},
    ):
        assert client._task_has_operator(benign_op) is False, benign_op

    for web_task in (
        {"search_param": "udm%253D%2B14"},
        {"search_param": "gl=us&udm=+web#top"},
        {"url": "https://www.google.com/search?q=seo&UDM=+WEB"},
    ):
        assert client._web_mode(web_task) is True, web_task

    assert client._web_mode({"search_param": "udm=140"}) is False
    assert client._web_mode({"search_param": "udm=webinar"}) is False

    # End-to-end preflight enforcement before HTTP
    sent = _mock_dfs(monkeypatch, [])
    with pytest.raises(CostLimitError) as op_err:
        api_request(
            "/serp/google/organic/live/advanced",
            [{"keyword": "seo", "search_param": "q=site:reddit.com"}],
            credentials=AUTH,
            confirm=True,
            estimated_cost_usd=0.004,
            max_cost_usd=0.01,
        )
    assert op_err.value.details["operator_cost_multiplier"] == 5

    with pytest.raises(CostLimitError) as as_err:
        api_request(
            "/serp/google/organic/live/advanced",
            [{"url": "https://www.google.com/search?q=seo&as_sitesearch=reddit.com"}],
            credentials=AUTH,
            confirm=True,
            estimated_cost_usd=0.004,
            max_cost_usd=0.01,
        )
    assert as_err.value.details["operator_cost_multiplier"] == 5

    for bypass in (
        {"url": "https://www.google.com/search?q=seo&udm=+14"},
        {"keyword": "seo", "search_param": "udm+=+web"},
    ):
        with pytest.raises(RouteError):
            api_request("/serp/google/organic/live/advanced", [bypass], credentials=AUTH, confirm=True)
    assert sent == []


# --- M-03: llm_responses() / llm-responses upstream parameter validation ------------------------

def test_m03_llm_responses_provider_parameter_validation():
    # Auto-enables web_search=True when web search options are given with web_search=None
    _, cg_force = client._build_llm_responses_task("hi", provider="chatgpt", model_name="gpt-4o", force_web_search=True)
    assert cg_force["web_search"] is True and cg_force["force_web_search"] is True

    _, cg_country = client._build_llm_responses_task("hi", provider="chatgpt", model_name="gpt-4o", web_search_country_iso_code="us")
    assert cg_country["web_search"] is True and cg_country["web_search_country_iso_code"] == "US"

    _, cl_city = client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", web_search_city="Austin")
    assert cl_city["web_search"] is True and cl_city["web_search_city"] == "Austin"

    # Explicit web_search=False combined with web search options rejected
    for kwargs in (
        dict(provider="chatgpt", model_name="gpt-4o", web_search=False, force_web_search=True),
        dict(provider="chatgpt", model_name="gpt-4o", web_search=False, web_search_country_iso_code="US"),
        dict(provider="claude", model_name="claude-sonnet-4-5", web_search=False, web_search_city="Austin"),
    ):
        with pytest.raises(RouteError, match="web_search"):
            client._build_llm_responses_task("hi", **kwargs)

    # Perplexity accepts web_search_country_iso_code without adding web_search
    _, px = client._build_llm_responses_task("hi", provider="perplexity", model_name="sonar", web_search_country_iso_code="US")
    assert "web_search" not in px

    # max_output_tokens ceiling (<= 4096) across all 4 providers
    for prov, model in (("chatgpt", "gpt-4o"), ("claude", "claude-sonnet-4-5"), ("gemini", "gemini-2.5-pro"), ("perplexity", "sonar")):
        _, ok_task = client._build_llm_responses_task("hi", provider=prov, model_name=model, max_output_tokens=4096)
        assert ok_task["max_output_tokens"] == 4096
        with pytest.raises(RouteError, match="4096"):
            client._build_llm_responses_task("hi", provider=prov, model_name=model, max_output_tokens=4097)

    # Reasoning minimums (Claude >= 1025, Gemini >= 1024)
    with pytest.raises(RouteError, match="1025"):
        client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", use_reasoning=True, max_output_tokens=1024)
    assert client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", use_reasoning=True, max_output_tokens=1025)[1]["max_output_tokens"] == 1025

    with pytest.raises(RouteError, match="1024"):
        client._build_llm_responses_task("hi", provider="gemini", model_name="gemini-2.5-pro", use_reasoning=True, max_output_tokens=1023)
    assert client._build_llm_responses_task("hi", provider="gemini", model_name="gemini-2.5-pro", use_reasoning=True, max_output_tokens=1024)[1]["max_output_tokens"] == 1024

    # Provider-specific temperature ceilings
    assert client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", temperature=1.0)[1]["temperature"] == 1.0
    with pytest.raises(RouteError, match="temperature"):
        client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", temperature=1.01)

    assert client._build_llm_responses_task("hi", provider="perplexity", model_name="sonar", temperature=1.9)[1]["temperature"] == 1.9
    with pytest.raises(RouteError, match="temperature"):
        client._build_llm_responses_task("hi", provider="perplexity", model_name="sonar", temperature=1.91)

    assert client._build_llm_responses_task("hi", provider="chatgpt", model_name="gpt-4o", temperature=2.0)[1]["temperature"] == 2.0
    assert client._build_llm_responses_task("hi", provider="gemini", model_name="gemini-2.5-pro", temperature=2.0)[1]["temperature"] == 2.0

    # temperature + top_p mutual exclusion on chatgpt and claude (allowed on gemini/perplexity)
    with pytest.raises(RouteError, match="top_p"):
        client._build_llm_responses_task("hi", provider="chatgpt", model_name="gpt-4o", temperature=0.5, top_p=0.9)
    with pytest.raises(RouteError, match="top_p"):
        client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", temperature=0.5, top_p=0.9)
    assert client._build_llm_responses_task("hi", provider="gemini", model_name="gemini-2.5-pro", temperature=0.5, top_p=0.9)[1]["top_p"] == 0.9

    # Claude use_reasoning=True exclusions (temperature, top_p, force_web_search=True)
    with pytest.raises(RouteError, match="use_reasoning"):
        client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", use_reasoning=True, temperature=0.5)
    with pytest.raises(RouteError, match="use_reasoning"):
        client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", use_reasoning=True, top_p=0.9)
    with pytest.raises(RouteError, match="use_reasoning"):
        client._build_llm_responses_task("hi", provider="claude", model_name="claude-sonnet-4-5", use_reasoning=True, force_web_search=True)


# --- M-04: Pure LF enforcement in check_release.py + *.svg in MANIFEST.in -----------------------

def test_m04_manifest_includes_svg_and_check_release_catches_crlf(tmp_path):
    root = Path(__file__).resolve().parents[1]
    manifest_text = (root / "MANIFEST.in").read_text(encoding="utf-8")
    assert "*.svg" in manifest_text

    import importlib.util
    spec = importlib.util.spec_from_file_location("check_release", root / "scripts" / "check_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.check(root) == []

    # Synthetic CRLF file triggers check_release failure
    crlf_file = tmp_path / "sample.py"
    crlf_file.write_bytes(b"x = 1\r\n")
    issues = mod.check(tmp_path)
    assert any("CRLF or CR line ending in sample.py" in msg for msg in issues)


# --- L-01: Stop redundant SERP retries, informational tokens, corroborated canary domains -------

def test_l01_stops_redundant_repulls_when_identical_top10_and_only_consensus_fired(monkeypatch):
    # DFS returns the exact same top-10 twice (no AIO, no canary -> only independent_consensus fires).
    same_env = _serp_env(REAL, checks=["from_web"])
    # Swap rank 1 vs independent so swapped_strict consensus disagrees without any AIO or poison signal.
    ind_swapped = [REAL[1], REAL[0]] + REAL[2:]
    sent = _mock_dfs(monkeypatch, [same_env, same_env, same_env])
    with pytest.raises(UnverifiedSerpError) as caught:
        serp(
            "rank tracker tool",
            max_poison_retries=2,
            independent_sites=ind_swapped,
            credentials=AUTH,
            confirm=True,
            estimated_cost_usd=0.004,
            max_cost_usd=0.05,
        )
    # Must stop after retry #1 (2 total pulls), NOT waste retry #2!
    assert len(sent) == 2
    assert caught.value.response["tasks"][0]["result"][0]["serp_integrity"]["retry_attempts"] == 1


def test_l01_informational_tokens_and_corroborated_canary_domains(monkeypatch):
    assert {"documentation", "docs", "tutorial", "reference"} <= INFORMATIONAL_QUERY_TOKENS

    # "python documentation" with Wikipedia in top 5 passes cleanly in 1 pull (informational token)
    py_doms = ["docs.python.org", "python.org", "en.wikipedia.org"] + REAL[3:]
    py_ind = ["python.org", "python.org", "wikipedia.org"] + REAL[3:]
    sent = _mock_dfs(monkeypatch, [_serp_env(py_doms, keyword="python documentation", checks=["from_web"])])
    res_doc = serp(
        "python documentation",
        max_poison_retries=2,
        independent_sites=py_ind,
        credentials=AUTH,
        confirm=True,
        estimated_cost_usd=0.004,
        max_cost_usd=0.02,
    )
    assert len(sent) == 1
    assert res_doc["tasks"][0]["result"][0]["serp_integrity"]["status"] == "clean"
    assert res_doc["tasks"][0]["result"][0]["serp_integrity"]["verified"] is True

    # Non-informational query where Wikipedia legitimately ranks in BOTH DFS and Firecrawl top 5
    # clears corroborated canary on passing independent consensus (1 pull, verified=True)
    tech_doms = ["python.org", "en.wikipedia.org", "realpython.com"] + REAL[3:]
    tech_ind = ["python.org", "wikipedia.org", "realpython.com"] + REAL[3:]
    sent2 = _mock_dfs(monkeypatch, [_serp_env(tech_doms, keyword="python programming", checks=["from_web"])])
    res_corrob = serp(
        "python programming",
        max_poison_retries=2,
        independent_sites=tech_ind,
        credentials=AUTH,
        confirm=True,
        estimated_cost_usd=0.004,
        max_cost_usd=0.02,
    )
    assert len(sent2) == 1
    integ = res_corrob["tasks"][0]["result"][0]["serp_integrity"]
    assert integ["status"] == "clean"
    assert integ["verified"] is True
    assert integ["corroborated_canary_hits"] == ["en.wikipedia.org"]

    # verify_serp_envelope also clears corroborated canary when consensus passes
    raw_q = _serp_env(tech_doms, keyword="python programming", checks=["from_web"])
    verify_serp_envelope(raw_q, independent_sites=tech_ind)
    assert raw_q["tasks"][0]["result"][0]["serp_integrity"]["verified"] is True
    assert raw_q["tasks"][0]["result"][0]["serp_integrity"]["status"] == "clean"

    # Uncorroborated canary (location_coordinate used OR missing from independent top 5) stays suspect_poisoned
    coord_env = _serp_env(tech_doms, keyword="python programming", checks=["from_web"], location_coordinate="40.7,-74.0,12z")
    _mock_dfs(monkeypatch, [coord_env])
    with pytest.raises(UnverifiedSerpError) as coord_err:
        serp(
            "python programming",
            location_coordinate="40.7,-74.0,12z",
            max_poison_retries=0,
            independent_sites=tech_ind,
            credentials=AUTH,
            confirm=True,
            estimated_cost_usd=0.004,
            max_cost_usd=0.02,
        )
    assert coord_err.value.response["tasks"][0]["result"][0]["serp_integrity"]["status"] == "suspect_poisoned"


# --- L-02: ResponseFile.__exit__ TOCTOU & tilde expansion ---------------------------------------

def test_l02_response_file_tilde_cleanup_and_toctou_inode_guard(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    # Tilde path is expanded and unlinked cleanly when an exception happens before write()
    tilde_path = Path("~/unwritten_serp.json")
    expanded = tmp_path / "unwritten_serp.json"
    with pytest.raises(RuntimeError):
        with ResponseFile(tilde_path) as rf:
            assert rf.target == expanded.absolute()
            assert expanded.exists()
            raise RuntimeError("boom before write")
    assert not expanded.exists()

    # CLI output_file reports expanded destination.target
    monkeypatch.setattr(cli, "api_request", lambda *a, **kw: {"status_code": 20000, "cost": 0, "tasks": []})
    assert cli.main(["call", "/appendix/status", "--execute", "--output", "~/saved_status.json"]) == 0
    displayed = json.loads(capsys.readouterr().out)
    assert displayed["output_file"] == str((tmp_path / "saved_status.json").absolute())

    # TOCTOU: if the reserved path is replaced by a different file (different inode), __exit__ refuses to unlink it
    hold = tmp_path / "hold.json"
    victim = tmp_path / "race.json"
    with pytest.raises(RuntimeError):
        with ResponseFile(victim) as rf:
            rf.stream.close()
            rf.stream = None
            victim.rename(hold)  # keep original inode alive at `hold`, so `victim` gets a guaranteed new inode
            victim.write_bytes(b"")
            raise RuntimeError("abort")
    assert victim.exists()
    assert hold.exists()


# --- L-03: _clean_firecrawl_api_key printable ASCII + serp() estimated_cost_usd guard -----------

def test_l03_firecrawl_key_ascii_only_and_serp_requires_estimated_cost_usd(monkeypatch, capsys):
    for bad_key in ("fc-key\u200b", "fc\u2013key", "fc key", "fc-key\u00a0", "fc\u00a0key", "fc-🔥"):
        assert truth_gate._clean_firecrawl_api_key(bad_key) is None

    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-bad\u200b")
    monkeypatch.setenv("FIRECRAWL_DISABLE_USER_ENV", "1")
    assert cli.main(["doctor"]) == 0
    assert json.loads(capsys.readouterr().out)["firecrawl_api_key_configured"] is False

    # serp() with max_cost_usd but without estimated_cost_usd raises CostLimitError before HTTP
    sent = _mock_dfs(monkeypatch, [_serp_env(REAL)])
    with pytest.raises(CostLimitError, match="requires a reviewed estimated_cost_usd"):
        serp("python", confirm=True, credentials=AUTH, max_cost_usd=0.05)
    assert sent == []


# --- L-04: _normalize_target_domain strict host validation + chat_gpt US/en constraint ----------

def test_l04_normalize_target_domain_and_llm_mentions_chatgpt_locale():
    assert client._normalize_target_domain("example.com:8080") == "example.com"
    assert client._normalize_target_domain("https://www.Example.com:443/path?x=1") == "example.com"
    assert client._normalize_target_domain("sub.example.co.uk/about") == "sub.example.co.uk"

    for bad in (
        "example.com:abc",
        "example.com:0",
        "example.com:99999",
        "example.com:",
        "https://example.com:99999/",
        "example.com?x=1",
        "example.com#frag",
        "user@example.com",
        "https://user@example.com/path",
        "bad domain.com",
        "example.com\tpath",
        "-bad.com",
        "127.0.0.1",
        "ftp://example.com",
    ):
        with pytest.raises(RouteError, match="valid domain"):
            client._normalize_target_domain(bad)

    # llm_mentions platform="chat_gpt" supports US/en plus international country/language pairs
    assert client._build_llm_mentions_task("python", platform="chat_gpt", location_code=2840, language_code="en")[1]["platform"] == "chat_gpt"
    assert client._build_llm_mentions_task("python", platform="chat_gpt", location_name="United States", language_code="en")[1]["location_name"] == "United States"
    assert client._build_llm_mentions_task("python", platform="chat_gpt", location_code=2826, language_code="en")[1]["location_code"] == 2826
    assert client._build_llm_mentions_task("python", platform="chat_gpt", location_code=2276, language_code="de")[1]["language_code"] == "de"
    assert client._build_llm_mentions_task("python", platform="chat_gpt", location_name="United Kingdom", language_code="en")[1]["location_name"] == "United Kingdom"
    assert client._build_llm_mentions_task("python", platform="google", location_code=2826, language_code="de")[1]["location_code"] == 2826
    with pytest.raises(RouteError, match="platform must be"):
        client._build_llm_mentions_task("python", platform="bing")


# --- N-01: Evergreen slot-2 SVG, README alt text, docs/INSTALL.md, CITATION.cff parity ----------

def test_n01_evergreen_card_readme_install_and_citation_parity(tmp_path):
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "53-route" not in readme
    assert "03 SHA-256 evidence bank" in readme

    svg_raw = (root / "assets" / "cards" / "r1" / "slot-2-three-pillars.svg").read_bytes()
    assert b"\r" not in svg_raw
    svg_text = svg_raw.decode("utf-8")
    assert "<text" not in svg_text
    ET.fromstring(svg_text)

    install = (root / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    assert "0.1.12" not in install
    assert "v0.2.1" in install

    # _check_version_parity catches CITATION.cff drift
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_release", root / "scripts" / "check_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    (tmp_path / "pyproject.toml").write_text('version = "0.2.0"\n', encoding="utf-8")
    pkg = tmp_path / "src" / "legends_dataforseo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "0.2.0"\n', encoding="utf-8")
    (pkg / "routes.json").write_text('{"version": "0.2.0"}\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("## 0.2.0 - 2026-12-03\n", encoding="utf-8")
    (tmp_path / "CITATION.cff").write_text('version: "0.1.99"\n', encoding="utf-8")
    errs: list[str] = []
    mod._check_version_parity(tmp_path, errs)
    assert len(errs) == 1 and "CITATION=0.1.99" in errs[0]
