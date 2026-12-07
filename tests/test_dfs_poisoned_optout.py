"""Caller-class tests for DataForSEO resolve_poisoned_results (client/dossier ON vs bulk research OFF)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys

SRC = str(Path(__file__).resolve().parents[1] / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import pytest

from legends_dataforseo import (
    ALLOW_POISONED_ENV,
    CostLimitError,
    Credentials,
    RouteError,
    api_request,
    cli,
    client,
    serp,
    serp_bulk,
)

AUTH = Credentials("fixture-login", "fixture-secret", source="explicit")
ORGANIC_LIVE = "/v3/serp/google/organic/live/advanced"
ORGANIC_TASK_POST = "/v3/serp/google/organic/task_post"
REAL = [
    "toptal.com", "gigster.com", "clutch.co", "fractional.io", "chiefoffice.com",
    "ctoacademy.com", "forbes.com", "hbr.org", "stripe.com", "linear.app",
]


def _block(domains, *, keyword="fractional cto", aio_domains=None):
    items = []
    if aio_domains:
        items.append({
            "type": "ai_overview",
            "references": [{"domain": d, "url": f"https://{d}/a"} for d in aio_domains],
        })
    for rank, dom in enumerate(domains, 1):
        items.append({
            "type": "organic",
            "rank_group": rank,
            "rank_absolute": rank,
            "domain": dom,
            "url": f"https://{dom}/p",
            "title": f"{dom} title",
            "breadcrumb": f"https://{dom}",
        })
    return {"keyword": keyword, "items": items}


def _envelope(result_block, *, task_data=None, task_id="t-1", cost=0.002):
    return {
        "status_code": 20000,
        "cost": cost,
        "tasks": [{
            "id": task_id,
            "status_code": 20000,
            "cost": cost,
            "data": dict(task_data or {"keyword": result_block["keyword"]}),
            "result": [result_block],
        }],
    }


def _fake_transport(monkeypatch, responses):
    sent = []
    queue = list(responses)

    def fake_open(req, timeout):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        sent.append((req.full_url, body, timeout))
        return io.BytesIO(json.dumps(queue.pop(0)).encode("utf-8"))

    monkeypatch.setattr(client, "_open", fake_open)
    return sent


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ALLOW_POISONED_ENV, raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)


# --- Client / Dossier caller class (must keep resolve_poisoned_results=True) ------------------

def test_client_dossier_callers_keep_resolve_poisoned_on(monkeypatch):
    live_resp = _envelope(
        _block(REAL),
        task_data={"keyword": "fractional cto", "resolve_poisoned_results": True},
        cost=0.004,
    )
    queued_resp = {
        "status_code": 20000,
        "cost": 0.0024,
        "tasks": [{"id": "q-client", "status_code": 20100, "cost": 0.0024, "result": None}],
    }
    sent = _fake_transport(monkeypatch, [live_resp, live_resp, queued_resp])

    # 1) serp() default -> client/dossier class, resolve_poisoned_results=True
    res = serp(
        "fractional cto",
        independent_sites=REAL,
        credentials=AUTH,
        confirm=True,
        estimated_cost_usd=0.004,
        max_cost_usd=0.004,
    )
    assert sent[0][1][0]["resolve_poisoned_results"] is True
    assert res["legends_serp"]["caller_class"] == "client_dossier"
    assert res["legends_serp"]["integrity"] == "protected"
    assert res["legends_serp"]["verified"] is True

    # 2) raw api_request live -> client/dossier default injects True
    api_request(ORGANIC_LIVE, [{"keyword": "fractional cto"}], credentials=AUTH, confirm=True)
    assert sent[1][1][0]["resolve_poisoned_results"] is True

    # 3) raw api_request task_post -> client/dossier default injects True
    api_request(ORGANIC_TASK_POST, [{"keyword": "fractional cto", "depth": 100}], credentials=AUTH, confirm=True)
    assert sent[2][1][0]["resolve_poisoned_results"] is True


def test_client_dossier_cli_preview_keeps_resolve_poisoned_on(tmp_path, capsys):
    assert cli.main(["serp", "fractional cto"]) == 0
    serp_preview = json.loads(capsys.readouterr().out)
    assert serp_preview["caller_class"] == "client_dossier"
    assert serp_preview["body"][0]["resolve_poisoned_results"] is True

    body_file = tmp_path / "client_queue.json"
    body_file.write_text(json.dumps([{"keyword": "fractional cto", "depth": 10}]), encoding="utf-8")
    assert cli.main(["call", "/serp/google/organic/task_post", "--body-file", str(body_file)]) == 0
    call_preview = json.loads(capsys.readouterr().out)
    assert call_preview["caller_class"] == "client_dossier"
    assert call_preview["body"][0]["resolve_poisoned_results"] is True


# --- Bulk / Research caller class (must explicitly send resolve_poisoned_results=False) -------

def test_api_request_bulk_research_explicitly_sets_resolve_false_without_env(monkeypatch):
    live_resp = _envelope(
        _block(REAL),
        task_data={"keyword": "bulk kw", "resolve_poisoned_results": False},
        cost=0.002,
    )
    queued_resp = {
        "status_code": 20000,
        "cost": 0.0012,
        "tasks": [
            {"id": "q-1", "status_code": 20100, "cost": 0.0006, "result": None},
            {"id": "q-2", "status_code": 20100, "cost": 0.0006, "result": None},
        ],
    }
    sent = _fake_transport(monkeypatch, [live_resp, queued_resp])

    # Omitted resolve_poisoned_results must become EXPLICIT False (not omitted) for Dec 21 safety.
    live_in = [{"keyword": "bulk kw", "location_code": 2840}]
    res_live = api_request(
        ORGANIC_LIVE,
        live_in,
        credentials=AUTH,
        confirm=True,
        bulk_research=True,
        estimated_cost_usd=0.002,
        max_cost_usd=0.002,
    )
    assert sent[0][1][0]["resolve_poisoned_results"] is False
    assert "resolve_poisoned_results" not in live_in[0]  # caller dict not mutated
    integ = res_live["tasks"][0]["result"][0]["serp_integrity"]
    assert integ["integrity"] == "unprotected"
    assert integ["verified"] is False

    # Standard queue task_post batch -> explicit False on EVERY task
    queue_in = [
        {"keyword": "kw one", "location_code": 2840, "depth": 10},
        {"keyword": "kw two", "location_code": 2840, "depth": 100, "search_param": "udm=14"},
    ]
    api_request(ORGANIC_TASK_POST, queue_in, credentials=AUTH, confirm=True, bulk_research=True)
    assert [t["resolve_poisoned_results"] for t in sent[1][1]] == [False, False]


def test_api_request_bulk_research_rejects_conflicting_true_and_non_bool(monkeypatch):
    sent = _fake_transport(monkeypatch, [])
    with pytest.raises(RouteError, match="bulk_research=True conflicts"):
        api_request(
            ORGANIC_LIVE,
            [{"keyword": "x", "resolve_poisoned_results": True}],
            credentials=AUTH,
            confirm=True,
            bulk_research=True,
        )
    with pytest.raises(RouteError, match="must be False or omitted"):
        api_request(
            ORGANIC_LIVE,
            [{"keyword": "x", "resolve_poisoned_results": "false"}],
            credentials=AUTH,
            confirm=True,
            bulk_research=True,
        )
    with pytest.raises(ValueError, match="bulk_research must be a boolean"):
        api_request(ORGANIC_LIVE, [{"keyword": "x"}], credentials=AUTH, confirm=True, bulk_research="yes")
    assert sent == []


def test_serp_bulk_research_sends_explicit_false_skips_retries_and_uses_base_floor(monkeypatch):
    # Even if the returned SERP triggers a decoy signal (disjoint AIO), bulk_research=True must NOT
    # retry with resolve_poisoned_results=True or raise UnverifiedSerpError.
    filler = [f"filler{i}.example" for i in range(1, 11)]
    decoy_env = _envelope(
        _block(filler, keyword="bulk topic", aio_domains=REAL[:5]),
        task_data={"keyword": "bulk topic", "resolve_poisoned_results": False},
        cost=0.002,
    )
    sent = _fake_transport(monkeypatch, [decoy_env])

    res = serp(
        "bulk topic",
        bulk_research=True,
        max_poison_retries=2,
        credentials=AUTH,
        confirm=True,
        estimated_cost_usd=0.002,
        max_cost_usd=0.002,
    )
    assert len(sent) == 1
    assert sent[0][1][0]["resolve_poisoned_results"] is False
    assert "resolve_goto_urls" not in sent[0][1][0]
    meta = res["legends_serp"]
    assert meta["caller_class"] == "bulk_research"
    assert meta["integrity"] == "unprotected"
    assert meta["verified"] is False
    assert meta["verification"]["status"] == "resolve_off"
    assert meta["verification"]["caller_class"] == "bulk_research"
    assert meta["resolve_poisoned_results_default"] is False
    assert len(meta["attempts"]) == 1

    # Conflicting arguments rejected cleanly with zero HTTP calls
    with pytest.raises(ValueError, match="bulk_research=True conflicts"):
        serp("bulk topic", bulk_research=True, resolve_poisoned_results=True, credentials=AUTH, confirm=True)
    with pytest.raises(ValueError, match="bulk_research must be a boolean"):
        serp("bulk topic", bulk_research="yes", credentials=AUTH, confirm=True)


def test_serp_bulk_helper_queue_and_live_paths(monkeypatch):
    queue_resp = {
        "status_code": 20000,
        "cost": 0.0018,
        "tasks": [
            {"id": "b-1", "status_code": 20100, "result": None},
            {"id": "b-2", "status_code": 20100, "result": None},
            {"id": "b-3", "status_code": 20100, "result": None},
        ],
    }
    live_resp = _envelope(
        _block(REAL, keyword="single bulk"),
        task_data={"keyword": "single bulk", "resolve_poisoned_results": False},
        cost=0.002,
    )
    sent = _fake_transport(monkeypatch, [queue_resp, live_resp])

    serp_bulk(
        ["kw 1", "kw 2", "kw 3"],
        mode="queue",
        depth=10,
        priority=1,
        tag="research-batch",
        credentials=AUTH,
        confirm=True,
    )
    assert sent[0][0].endswith("/serp/google/organic/task_post")
    assert len(sent[0][1]) == 3
    assert all(t["resolve_poisoned_results"] is False for t in sent[0][1])
    assert all("resolve_goto_urls" not in t for t in sent[0][1])
    assert all(t["priority"] == 1 and t["tag"] == "research-batch" for t in sent[0][1])

    live = serp_bulk(
        ["single bulk"],
        mode="live",
        depth=10,
        resolve_goto_urls=True,
        credentials=AUTH,
        confirm=True,
        estimated_cost_usd=0.002,
        max_cost_usd=0.002,
    )
    assert sent[1][0].endswith("/serp/google/organic/live/advanced")
    assert sent[1][1][0]["resolve_poisoned_results"] is False
    assert sent[1][1][0]["resolve_goto_urls"] is True
    assert live["tasks"][0]["result"][0]["serp_integrity"]["integrity"] == "unprotected"
    assert live["tasks"][0]["result"][0]["serp_integrity"]["verified"] is False


def test_serp_bulk_validation_guards(monkeypatch):
    sent = _fake_transport(monkeypatch, [])
    with pytest.raises(ValueError, match="mode must be"):
        serp_bulk(["kw"], mode="invalid", credentials=AUTH, confirm=True)
    with pytest.raises(RouteError):
        serp_bulk([], credentials=AUTH, confirm=True)
    with pytest.raises(RouteError):
        serp_bulk("not-a-list", credentials=AUTH, confirm=True)
    with pytest.raises(RouteError):
        serp_bulk(["a", "b"], mode="live", credentials=AUTH, confirm=True)
    with pytest.raises(RouteError):
        serp_bulk([f"kw-{i}" for i in range(101)], mode="queue", credentials=AUTH, confirm=True)
    with pytest.raises(ValueError, match="always runs with bulk_research=True"):
        serp_bulk(["kw"], bulk_research=False, credentials=AUTH, confirm=True)
    # Base floor is still enforced without resolve surcharge ($0.002 for depth=10 live).
    with pytest.raises(CostLimitError):
        serp_bulk(
            ["kw"],
            mode="live",
            depth=10,
            credentials=AUTH,
            confirm=True,
            estimated_cost_usd=0.001,
            max_cost_usd=0.001,
        )
    assert sent == []


def test_cli_bulk_research_preview_and_execute(monkeypatch, tmp_path, capsys):
    # 1) CLI serp --bulk-research preview (no LEGENDS_DFS_ALLOW_POISONED required)
    assert cli.main(["serp", "bulk research kw", "--bulk-research"]) == 0
    serp_preview = json.loads(capsys.readouterr().out)
    assert serp_preview["caller_class"] == "bulk_research"
    assert serp_preview["body"][0]["resolve_poisoned_results"] is False
    assert "resolve_goto_urls" not in serp_preview["body"][0]
    assert serp_preview["baseline_cost_usd"] == 0.002

    # 2) CLI call /serp/google/organic/task_post --bulk-research preview
    body_file = tmp_path / "bulk_tasks.json"
    body_file.write_text(
        json.dumps([{"keyword": "kw a", "depth": 10}, {"keyword": "kw b", "depth": 10}]),
        encoding="utf-8",
    )
    assert cli.main(["call", "/serp/google/organic/task_post", "--body-file", str(body_file), "--bulk-research"]) == 0
    call_preview = json.loads(capsys.readouterr().out)
    assert call_preview["caller_class"] == "bulk_research"
    assert [t["resolve_poisoned_results"] for t in call_preview["body"]] == [False, False]

    # 3) CLI execute on both serp --bulk-research and call --bulk-research
    monkeypatch.setenv("DATAFORSEO_LOGIN", "fixture-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "fixture-secret")
    live_resp = _envelope(
        _block(REAL, keyword="bulk research kw"),
        task_data={"keyword": "bulk research kw", "resolve_poisoned_results": False},
        cost=0.002,
    )
    queue_resp = {
        "status_code": 20000,
        "cost": 0.0024,
        "tasks": [
            {"id": "q-a", "status_code": 20100, "result": None},
            {"id": "q-b", "status_code": 20100, "result": None},
        ],
    }
    sent = _fake_transport(monkeypatch, [live_resp, queue_resp])

    assert cli.main([
        "serp", "bulk research kw", "--bulk-research",
        "--execute", "--estimated-cost-usd", "0.002", "--max-cost-usd", "0.002",
    ]) == 0
    exec_serp = json.loads(capsys.readouterr().out)
    assert sent[0][1][0]["resolve_poisoned_results"] is False
    assert exec_serp["legends_serp"]["caller_class"] == "bulk_research"
    assert exec_serp["legends_serp"]["integrity"] == "unprotected"
    assert exec_serp["legends_serp"]["verified"] is False

    assert cli.main([
        "call", "/serp/google/organic/task_post", "--body-file", str(body_file), "--bulk-research",
        "--execute", "--estimated-cost-usd", "0.0024", "--max-cost-usd", "0.0024",
    ]) == 0
    capsys.readouterr()
    assert [t["resolve_poisoned_results"] for t in sent[1][1]] == [False, False]
