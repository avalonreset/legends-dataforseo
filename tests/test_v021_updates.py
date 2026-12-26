"""0.2.1 hermetic tests: international ChatGPT LLM Mentions, goto_url_converter, web_mode, results_container, and depth alignment."""

from __future__ import annotations

import io
import json

import pytest

from legends_dataforseo import (
    CostLimitError,
    Credentials,
    RouteError,
    SERP_TIMEOUT_S,
    api_request,
    assess_decoy_signals,
    assess_serp_integrity,
    cli,
    client,
    estimate_cost,
    llm_mentions,
    load_routes,
    maps,
    normalize_serp_envelope,
    organic_site_keys,
    route_for,
    serp,
    serp_bulk,
    tasks,
    verify_serp_envelope,
)

AUTH = Credentials("fixture-login", "fixture-secret", source="explicit")

DEC_2026_CHATGPT_LOCALES = [
    (2840, "en"),
    (2840, "es"),
    (2826, "en"),
    (2124, "en"),
    (2124, "fr"),
    (2250, "fr"),
    (2276, "de"),
    (2380, "it"),
    (2528, "nl"),
    (2616, "pl"),
    (2724, "es"),
    (2752, "sv"),
    (2036, "en"),
    (2356, "en"),
    (2356, "hi"),
    (2392, "ja"),
]

V021_ROUTES = {
    "goto-url-converter": ("appendix", "POST", "/appendix/goto_url_converter", "live", 0.001),
    "web-mode": ("serp", "POST", "/serp/google/web_mode/live/advanced", "live", 0.002),
    "web-mode-regular": ("serp", "POST", "/serp/google/web_mode/live/regular", "live", 0.002),
    "web-mode-html": ("serp", "POST", "/serp/google/web_mode/live/html", "live", 0.002),
    "web-mode-task-post": ("serp", "POST", "/serp/google/web_mode/task_post", "standard_queue", 0.0006),
    "web-mode-tasks-ready": ("serp", "GET", "/serp/google/web_mode/tasks_ready", "free", 0.0),
    "web-mode-task-get": ("serp", "GET", "/serp/google/web_mode/task_get/advanced/{id}", "free", 0.0),
    "web-mode-task-get-regular": ("serp", "GET", "/serp/google/web_mode/task_get/regular/{id}", "free", 0.0),
    "web-mode-task-get-html": ("serp", "GET", "/serp/google/web_mode/task_get/html/{id}", "free", 0.0),
}


def _mock_transport(monkeypatch, responses=None):
    sent = []
    queue = list(responses or [])

    def fake_open(request, timeout):
        body = json.loads(request.data.decode("utf-8")) if request.data else None
        sent.append((request.full_url, request.get_method(), body, timeout))
        payload = queue.pop(0) if queue else {
            "status_code": 20000,
            "cost": 0.001,
            "tasks": [{"id": "t-1", "status_code": 20000, "result": []}],
        }
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(client, "_open", fake_open)
    return sent


# --- 1. International ChatGPT LLM Mentions -------------------------------------------------------

@pytest.mark.parametrize("location_code,language_code", DEC_2026_CHATGPT_LOCALES)
def test_llm_mentions_chatgpt_accepts_all_16_documented_locales(location_code, language_code):
    route_name, task = client._build_llm_mentions_task(
        "technical seo",
        platform="chat_gpt",
        location_code=location_code,
        language_code=language_code,
    )
    assert route_name == "llm-mentions-target-metrics-lite"
    assert task["platform"] == "chat_gpt"
    assert task["location_code"] == location_code
    assert task["language_code"] == language_code


def test_llm_mentions_chatgpt_international_cli_and_pass_through(capsys, monkeypatch):
    assert cli.main([
        "llm-mentions", "example.de", "--target-type", "domain",
        "--platform", "chatgpt", "--location-code", "2276", "--language-code", "de", "--dry-run",
    ]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["path"] == "/ai_optimization/llm_mentions/target_metrics_lite/live"
    assert preview["body"] == [{
        "language_code": "de",
        "location_code": 2276,
        "platform": "chat_gpt",
        "target": [{"domain": "example.de"}],
    }]

    sent = _mock_transport(monkeypatch)
    llm_mentions(
        "seo",
        platform="chat_gpt",
        location_name="Japan",
        language_code="ja",
        confirm=True,
        credentials=AUTH,
        estimated_cost_usd=0.1,
        max_cost_usd=0.1,
    )
    assert sent[0][2][0]["location_name"] == "Japan"
    assert sent[0][2][0]["language_code"] == "ja"
    assert sent[0][2][0]["platform"] == "chat_gpt"


# --- 2. New Dec 16 Routes: goto_url_converter & serp/google/web_mode/* ---------------------------

def test_v021_routes_registered_with_aliases_estimates_and_wait_support():
    catalog = load_routes()
    assert catalog["version"] == "0.2.1"
    assert len(catalog["routes"]) == 110
    for name, (section, method, path, mode, usd) in V021_ROUTES.items():
        route = route_for(name)
        assert (route["section"], route["method"], route["path"], route["mode"]) == (section, method, path, mode)
        assert estimate_cost(name)["estimated_cost_usd"] == usd, name
        if method == "GET" and not route["charged"]:
            concrete = path.replace("{id}", "abc-123")
            assert client._known_free_get(concrete), name
            if "/task_get/" in path:
                assert tasks.retrieval_path(concrete) == concrete
    assert route_for("goto-converter")["name"] == "goto-url-converter"
    assert route_for("google-web-mode")["name"] == "web-mode"
    assert route_for("web-mode-task-get-advanced")["name"] == "web-mode-task-get"


def test_goto_url_converter_validation_and_cost_floor(monkeypatch):
    sent = _mock_transport(monkeypatch)
    # Valid 1..100 goto_urls succeeds
    api_request(
        "/appendix/goto_url_converter",
        [{"goto_urls": ["https://www.google.com/goto?url=abc"], "tag": "batch-1"}],
        confirm=True,
        credentials=AUTH,
        estimated_cost_usd=0.001,
        max_cost_usd=0.001,
    )
    assert sent[0][0].endswith("/appendix/goto_url_converter")
    assert sent[0][2] == [{"goto_urls": ["https://www.google.com/goto?url=abc"], "tag": "batch-1"}]

    # Boundary: 100 URLs allowed, 101 rejected offline
    api_request(
        "/appendix/goto_url_converter",
        [{"goto_urls": [f"https://www.google.com/goto?url={i}" for i in range(100)]}],
        confirm=True,
        credentials=AUTH,
        estimated_cost_usd=0.001,
        max_cost_usd=0.001,
    )
    assert len(sent) == 2

    with pytest.raises(RouteError, match="at most 100"):
        api_request(
            "/appendix/goto_url_converter",
            [{"goto_urls": [f"https://www.google.com/goto?url={i}" for i in range(101)]}],
            confirm=True,
            credentials=AUTH,
        )
    for bad_task in ({}, {"goto_urls": []}, {"goto_urls": "https://www.google.com/goto?url=1"}, {"goto_urls": [""]}):
        with pytest.raises(RouteError, match="nonempty goto_urls"):
            api_request("/appendix/goto_url_converter", [bad_task], confirm=True, credentials=AUTH)

    # Cost floor enforces $0.001/task
    with pytest.raises(CostLimitError, match="goto-url-converter"):
        api_request(
            "/appendix/goto_url_converter",
            [{"goto_urls": ["https://www.google.com/goto?url=a"]}],
            confirm=True,
            credentials=AUTH,
            estimated_cost_usd=0.0005,
            max_cost_usd=0.0005,
        )
    assert len(sent) == 2


def test_web_mode_omits_resolve_poisoned_enforces_5x_operator_and_udm_points_to_web_mode(monkeypatch, tmp_path, capsys):
    # Estimate 5x operator surcharge on web-mode live and queue
    assert estimate_cost("web-mode", depth=10)["estimated_cost_usd"] == 0.002
    op_est = estimate_cost("web-mode", depth=10, keyword="site:example.com seo")
    assert op_est["operator_cost_multiplier"] == 5
    assert op_est["estimated_cost_usd"] == 0.01
    q_op = estimate_cost("web-mode-task-post", depth=10, keyword="inurl:pricing")
    assert q_op["operator_cost_multiplier"] == 5
    assert q_op["estimated_cost_usd"] == 0.003

    # Live web_mode omits resolve_poisoned_results and uses SERP_TIMEOUT_S
    sent = _mock_transport(monkeypatch)
    api_request(
        "/serp/google/web_mode/live/advanced",
        [{"keyword": "technical seo", "location_code": 2840, "language_code": "en"}],
        confirm=True,
        credentials=AUTH,
        estimated_cost_usd=0.002,
        max_cost_usd=0.002,
    )
    assert sent[0][0].endswith("/serp/google/web_mode/live/advanced")
    assert "resolve_poisoned_results" not in sent[0][2][0]
    assert sent[0][3] == SERP_TIMEOUT_S

    # Free tasks_ready GET needs no confirm=True
    api_request("/serp/google/web_mode/tasks_ready", credentials=AUTH)
    assert sent[1][1] == "GET"

    # 5x operator guard fires on web_mode live
    with pytest.raises(CostLimitError, match="5x Google search-operator"):
        api_request(
            "/serp/google/web_mode/live/advanced",
            [{"keyword": "site:example.com seo"}],
            confirm=True,
            credentials=AUTH,
            estimated_cost_usd=0.002,
            max_cost_usd=0.005,
        )

    # Priority 2 + calculate_rectangles floor on web_mode task_post ($0.0012 + $0.0012 = $0.0024)
    with pytest.raises(CostLimitError):
        api_request(
            "/serp/google/web_mode/task_post",
            [{"keyword": "seo", "priority": 2, "calculate_rectangles": True}],
            confirm=True,
            credentials=AUTH,
            estimated_cost_usd=0.0012,
            max_cost_usd=0.002,
        )

    # CLI call preview warns on 5x operator on web_mode without injecting resolve_poisoned_results
    body_file = tmp_path / "web_mode.json"
    body_file.write_text(json.dumps([{"keyword": "site:reddit.com seo", "depth": 10}]), encoding="utf-8")
    assert cli.main(["call", "/serp/google/web_mode/live/advanced", "--body-file", str(body_file)]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["operator_cost_multiplier"] == 5
    assert preview["operator_baseline_cost_usd"] == 0.01
    assert "resolve_poisoned_results" not in preview["body"][0]

    # udm=14 / udm=web stays blocked on google/organic and points callers to web_mode
    with pytest.raises(RouteError, match="/serp/google/web_mode/"):
        api_request(
            "/serp/google/organic/live/advanced",
            [{"keyword": "seo", "search_param": "udm=14"}],
            confirm=True,
            credentials=AUTH,
        )
    with pytest.raises(RouteError, match="/serp/google/web_mode/"):
        api_request(
            "/serp/google/organic/live/advanced",
            [{"keyword": "seo", "search_param": "udm=web", "resolve_poisoned_results": True}],
            confirm=True,
            credentials=AUTH,
        )


def test_web_mode_responses_normalize_goto_and_stamp_unprotected(monkeypatch):
    assert client._is_web_mode_serp_result_path("/serp/google/web_mode/live/advanced")
    assert client._is_web_mode_serp_result_path("/serp/google/web_mode/live/regular")
    assert client._is_web_mode_serp_result_path("/serp/google/web_mode/task_get/advanced/abc-123")
    assert client._is_web_mode_serp_result_path("/serp/google/web_mode/task_get/regular/abc-123")
    assert not client._is_web_mode_serp_result_path("/serp/google/web_mode/task_post")
    assert not client._is_web_mode_serp_result_path("/serp/google/web_mode/tasks_ready")

    def make_web_mode_payload():
        return {
            "status_code": 20000,
            "cost": 0.002,
            "tasks": [{
                "id": "wm-1",
                "status_code": 20000,
                "data": {"se_type": "web_mode", "keyword": "technical seo audit"},
                "result": [{
                    "keyword": "technical seo audit",
                    "type": "web_mode",
                    "items": [
                        {
                            "type": "organic",
                            "rank_group": 1,
                            "domain": "google.com",
                            "url": "https://google.com/goto?url=opaque-wm-1",
                            "breadcrumb": "https://www.semrush.com \u203a siteaudit",
                            "website_name": "Semrush",
                            "title": "Free SEO Checker",
                        },
                        {
                            "type": "organic",
                            "rank_group": 2,
                            "domain": "google.com",
                            "url": "https://google.com/goto?url=opaque-wm-2",
                            "breadcrumb": None,
                            "website_name": "YouTube",
                            "title": "Technical SEO Walkthrough",
                        },
                    ],
                }],
            }],
        }

    _mock_transport(monkeypatch, responses=[make_web_mode_payload(), make_web_mode_payload()])

    live_res = api_request(
        "/serp/google/web_mode/live/advanced",
        [{"keyword": "technical seo audit", "location_code": 2840, "language_code": "en"}],
        confirm=True,
        credentials=AUTH,
        estimated_cost_usd=0.002,
        max_cost_usd=0.002,
    )
    get_res = api_request("/serp/google/web_mode/task_get/advanced/wm-1", credentials=AUTH)

    for env in (live_res, get_res):
        block = env["tasks"][0]["result"][0]
        items = block["items"]
        assert items[0]["raw_domain"] == "google.com"
        assert items[0]["domain"] == "www.semrush.com"
        assert items[0]["resolved_domain"] == "semrush.com"
        assert items[0]["goto_wrapped"] is True
        assert items[1]["resolved_domain"] == "youtube.com"
        assert items[1]["goto_wrapped"] is True
        integrity = block["serp_integrity"]
        assert integrity["organic_count"] == 2
        assert integrity["goto_wrapped_count"] == 2
        assert integrity["resolved_domain_count"] == 2
        assert integrity["integrity"] == "unprotected"
        assert integrity["verified"] is False
        assert integrity["unverified"] is True


# --- 3. Google SERP results_container (Shops is_store) Handling ----------------------------------

def test_results_container_nested_organic_unmasking_site_keys_and_decoy_overlap():
    store_goto_1 = {
        "type": "organic",
        "rank_group": 2,
        "rank_absolute": 3,
        "domain": "www.google.com",
        "url": "https://www.google.com/goto?url=opaque-store-1",
        "breadcrumb": "https://www.rei.com \u203a c \u203a hiking-boots",
        "title": "REI Hiking Boots",
        "checks": ["is_store", "from_web"],
    }
    store_goto_2 = {
        "type": "organic",
        "rank_group": 3,
        "rank_absolute": 4,
        "domain": "www.google.com",
        "url": "https://www.google.com/goto?url=opaque-store-2",
        "breadcrumb": "https://www.backcountry.com \u203a boots",
        "title": "Backcountry Boots",
        "checks": ["is_store"],
    }
    result_block = {
        "keyword": "hiking boots",
        "items": [
            {
                "type": "ai_overview",
                "references": [
                    {"domain": "outdoorgearlab.com", "url": "https://outdoorgearlab.com/boots"},
                    {"domain": "rei.com", "url": "https://www.rei.com/boots"},
                    {"domain": "backcountry.com", "url": "https://www.backcountry.com/boots"},
                ],
            },
            {
                "type": "organic",
                "rank_group": 1,
                "rank_absolute": 2,
                "domain": "outdoorgearlab.com",
                "url": "https://www.outdoorgearlab.com/boots",
                "title": "Best Hiking Boots",
            },
            {
                "type": "results_container",
                "title": "Shops",
                "items": [store_goto_1, store_goto_2],
            },
        ],
    }

    integrity = assess_serp_integrity(result_block, task_data={"keyword": "hiking boots", "resolve_poisoned_results": True})
    assert integrity["organic_count"] == 3
    assert integrity["goto_wrapped_count"] == 2
    assert integrity["resolved_domain_count"] == 3
    assert store_goto_1["goto_wrapped"] is True
    assert store_goto_1["resolved_domain"] == "rei.com"
    assert store_goto_1["domain"] == "www.rei.com"
    assert store_goto_2["resolved_domain"] == "backcountry.com"

    # organic_site_keys includes nested Shops organic domains in SERP order
    assert organic_site_keys(result_block, limit=10) == ["outdoorgearlab.com", "rei.com", "backcountry.com"]

    # AIO overlap sees nested Shops organic domains -> 3/3 = 1.0 (not falsely flagged as decoy!)
    decoy = assess_decoy_signals(result_block, task_data={"keyword": "hiking boots", "resolve_poisoned_results": True})
    assert decoy["suspect"] is False
    assert decoy["from_web_count"] == 1
    assert decoy["signals"]["aio_organic_disjoint"]["fired"] is False
    assert decoy["signals"]["aio_organic_disjoint"]["overlap"] == 1.0


def test_normalize_envelope_stamps_container_only_serp_and_aio_repair_replaces_poisoned_container():
    # Envelope whose organic items exist ONLY inside results_container still gets stamped
    container_only_env = {
        "status_code": 20000,
        "tasks": [{
            "id": "c-1",
            "status_code": 20000,
            "data": {"keyword": "running shoes", "resolve_poisoned_results": True},
            "result": [{
                "keyword": "running shoes",
                "items": [{
                    "type": "results_container",
                    "title": "Shops",
                    "items": [{
                        "type": "organic",
                        "domain": "google.com",
                        "url": "https://google.com/goto?url=shoe-1",
                        "breadcrumb": "https://www.nike.com \u203a running",
                        "checks": ["is_store"],
                    }],
                }],
            }],
        }],
    }
    normalize_serp_envelope(container_only_env)
    res_block = container_only_env["tasks"][0]["result"][0]
    assert "serp_integrity" in res_block
    assert res_block["serp_integrity"]["organic_count"] == 1
    assert res_block["serp_integrity"]["goto_wrapped_count"] == 1
    assert res_block["items"][0]["items"][0]["resolved_domain"] == "nike.com"

    # AIO-corroborated repair replaces poisoned results_container organic blocks too
    real_sites = [f"real{i}.com" for i in range(1, 7)]
    poisoned_env = {
        "status_code": 20000,
        "tasks": [{
            "id": "c-2",
            "status_code": 20000,
            "data": {"keyword": "running shoes", "resolve_poisoned_results": True},
            "result": [{
                "keyword": "running shoes",
                "items": [
                    {
                        "type": "ai_overview",
                        "references": [{"domain": d, "url": f"https://{d}/a"} for d in real_sites[:4]],
                    },
                    {
                        "type": "results_container",
                        "title": "Shops",
                        "items": [
                            {"type": "organic", "domain": f"fake{i}.example", "url": f"https://fake{i}.example/p", "checks": ["is_store"]}
                            for i in range(1, 6)
                        ],
                    },
                ],
            }],
        }],
    }
    ind_items = [{"url": f"https://{d}/guide", "title": d} for d in real_sites]
    verify_serp_envelope(poisoned_env, independent_items=ind_items, allow_repair=True)
    repaired_block = poisoned_env["tasks"][0]["result"][0]
    assert repaired_block["serp_integrity"]["verified"] is True
    assert repaired_block["serp_integrity"]["verified_basis"] == "independent_consensus_repaired"
    assert organic_site_keys(repaired_block, limit=10) == real_sites
    assert not any(it.get("type") == "results_container" for it in repaired_block["items"])


# --- 4. Live Google Organic Depth Alignment (200 live vs 700 queue/maps) -------------------------

def test_depth_limits_aligned_live_200_vs_queue_and_maps_700(monkeypatch, capsys):
    sent = _mock_transport(monkeypatch)
    # Live serp() rejects 201
    with pytest.raises(ValueError, match="between 1 and 200"):
        serp("seo", depth=201, credentials=AUTH, confirm=True)
    # Live serp_bulk rejects 201
    with pytest.raises(ValueError, match="between 1 and 200"):
        serp_bulk(["seo"], mode="live", depth=201, credentials=AUTH, confirm=True)
    # CLI serp rejects --depth 201, accepts --depth 200
    assert cli.main(["serp", "seo", "--depth", "201"]) == 2
    assert "between 1 and 200" in capsys.readouterr().err
    assert cli.main(["serp", "seo", "--depth", "200"]) == 0
    assert json.loads(capsys.readouterr().out)["body"][0]["depth"] == 200

    # Queue serp_bulk accepts depth=700, rejects 701
    serp_bulk(["seo"], mode="queue", depth=700, credentials=AUTH, confirm=True)
    assert sent[0][2][0]["depth"] == 700
    with pytest.raises(ValueError, match="between 1 and 700"):
        serp_bulk(["seo"], mode="queue", depth=701, credentials=AUTH, confirm=True)

    # Maps accepts depth=700, rejects 701 (Python + CLI)
    maps("coffee", location_coordinate="40.7,-74.0,15z", depth=700, credentials=AUTH, confirm=True)
    assert sent[1][2][0]["depth"] == 700
    with pytest.raises(ValueError, match="between 1 and 700"):
        maps("coffee", location_coordinate="40.7,-74.0,15z", depth=701, credentials=AUTH, confirm=True)
    assert cli.main(["maps", "coffee", "--location-coordinate", "40.7,-74.0,15z", "--depth", "700"]) == 0
    assert json.loads(capsys.readouterr().out)["body"][0]["depth"] == 700
    assert cli.main(["maps", "coffee", "--location-coordinate", "40.7,-74.0,15z", "--depth", "701"]) == 2
    assert "between 1 and 700" in capsys.readouterr().err
