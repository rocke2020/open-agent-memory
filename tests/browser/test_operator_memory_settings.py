"""Inspector behavior for user and operator memory settings."""

from urllib.parse import urlparse

from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import playwright


def test_collection_saves_and_resets_its_library_defaults(inspector_browser):
    browser, url = inspector_browser
    baseline = {
        "indexing_mode": "generative",
        "generate_abstract": True,
        "pdf_markdown_method": "local",
    }
    overrides = {}
    patches = []

    def respond(route):
        if route.request.method == "PATCH":
            patch = route.request.post_data_json
            patches.append(patch)
            for key, value in patch.items():
                if key != "expected_revision":
                    if value is None:
                        overrides.pop(key, None)
                    else:
                        overrides[key] = value
        route.fulfill(
            json={
                "revision": len(patches),
                "can_write": True,
                "baseline": baseline,
                "effective": baseline | overrides,
                "overrides": overrides,
            }
        )

    with browser.new_context(locale="en-US", viewport={"width": 320, "height": 844}) as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", lambda route: route.fulfill(json={"items": []}))
        retrieval = {"default_recall_level": "fast"}
        page.route(
            "**/retrieval-settings",
            lambda route: route.fulfill(
                json={
                    "revision": 0,
                    "baseline": retrieval,
                    "effective": retrieval,
                    "overrides": {},
                }
            ),
        )
        page.route("**/v1/users/alice/library-settings", respond)
        page.goto(url + "?view=configs")
        page.locator("#user").fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        library = page.locator("#library-settings")
        library.get_by_text("Library settings", exact=True).click()
        mode = library.get_by_role("combobox", name="Indexing mode", exact=True)
        playwright.expect(mode).to_have_value("generative")
        recall = page.get_by_role("combobox", name="Default recall mode", exact=True)
        recall.select_option("deep")
        abstracts = library.get_by_role("checkbox", name="Generate abstracts", exact=True)
        playwright.expect(abstracts).to_be_checked()
        enabled_color = abstracts.locator("..").evaluate("label => getComputedStyle(label).color")
        mode.select_option("light")
        playwright.expect(abstracts).to_be_disabled(timeout=1500)
        playwright.expect(abstracts).not_to_be_checked()
        assert abstracts.locator("..").evaluate("label => getComputedStyle(label).color") != (
            enabled_color
        )
        library.get_by_role("combobox", name="PDF reading method", exact=True).select_option(
            "mineru"
        )
        save = library.get_by_role("button", name="Save changes", exact=True)
        with page.expect_response("**/v1/users/alice/library-settings"):
            save.click()
        playwright.expect(mode).to_have_value("light")
        playwright.expect(abstracts).to_be_disabled()
        playwright.expect(recall).to_have_value("deep")
        assert patches == [
            {
                "expected_revision": 0,
                "indexing_mode": "light",
                "pdf_markdown_method": "mineru",
            }
        ]
        library.get_by_role("button", name="Reset Indexing mode to server default").click()
        playwright.expect(abstracts).to_be_enabled()
        playwright.expect(abstracts).to_be_checked()
        with page.expect_response("**/v1/users/alice/library-settings"):
            save.click()
        playwright.expect(mode).to_have_value("generative")
        assert patches[-1] == {"expected_revision": 1, "indexing_mode": None}


def test_administrator_can_monitor_and_edit_memory_settings(inspector_browser):
    browser, url = inspector_browser
    baseline = {
        "profile_enabled": True,
        "profile_max_output_tokens": 4096,
        "profile_max_input_tokens": 1000000,
        "profile_max_memory_tokens": 32768,
        "profile_refresh_mode": "incremental",
        "profile_evidence_packing": "standard",
        "profile_refresh_after_consolidation": True,
        "profile_refresh_cron": None,
        "profile_min_refresh_interval_seconds": 86400,
        "default_recall_level": "deep",
        "fast_context_max_tokens": 1800,
        "normal_context_max_tokens": 2700,
        "deep_context_max_tokens": 3600,
        "chunk_ingestion_target_estimated_tokens": 2048,
        "chunk_ingestion_max_estimated_tokens": 4096,
        "index_generation_token_budget": None,
        "conversation_batching_enabled": False,
        "conversation_batching_window_seconds": 180,
        "conversation_batching_max_turns": 30,
        "conversation_batching_idle_seconds": 125,
        "conversation_batching_max_estimated_tokens": 100000,
    }
    patches = []
    overrides = {}

    def respond(route):
        request = route.request
        path = urlparse(request.url).path
        if path == "/v1/capabilities":
            assert "authorization" not in request.headers
            route.fulfill(
                json={
                    "features": {
                        "operator_memory_settings": True,
                        "administrator_memory_settings": True,
                    }
                }
            )
            return
        assert request.headers.get("authorization") == "Bearer synthetic-admin-key"
        if path == "/v1/operator/monitoring":
            route.fulfill(
                json={
                    "observed_at": "2026-11-03T10:00:00Z",
                    "queue": {
                        "ready": 3,
                        "scheduled": 5,
                        "running": 2,
                        "expired_leases": 1,
                        "oldest_ready_seconds": 42,
                        "has_more": False,
                    },
                    "recent_operations": [
                        {
                            "kind": "index_interaction",
                            "status": "succeeded",
                            "created_at": "2026-11-03T09:00:00Z",
                            "updated_at": "2026-11-03T09:01:00Z",
                            "usage": {"input_tokens": 180, "output_tokens": 42},
                            "embedding_usage": {"input_tokens": 91},
                        },
                        {
                            "kind": "consolidate",
                            "status": "failed_terminal",
                            "updated_at": "2026-11-03T09:00:00Z",
                            "usage": {},
                            "embedding_usage": {},
                        },
                    ],
                }
            )
            return
        assert path == "/v1/operator/memory-settings"
        if request.method == "PATCH":
            patch = request.post_data_json
            patches.append(patch)
            for key, value in patch.items():
                if key == "expected_revision":
                    continue
                if value is None:
                    overrides.pop(key, None)
                else:
                    overrides[key] = value
        effective = baseline | overrides
        if overrides.get("profile_refresh_cron"):
            effective["profile_refresh_after_consolidation"] = False
        route.fulfill(
            json={
                "revision": 1 + len(patches),
                "baseline": baseline,
                "overrides": overrides,
                "effective": effective,
            }
        )

    context = browser.new_context(locale="en-US", viewport={"width": 320, "height": 844})
    try:
        page = context.new_page()
        page.set_default_timeout(5000)
        page.route("**/v1/**", respond)
        # Older servers advertise operator settings without an auth_mode or web sessions.
        session_requests = []

        def unsupported_session(route):
            session_requests.append(route.request.method)
            route.fulfill(status=404)

        page.route("**/ui/session", unsupported_session)
        page.route(
            "**/health/ready",
            lambda route: route.fulfill(
                json={
                    "ready": True,
                    "database": "connected",
                    "schema": "current",
                    "embedded_worker_running": True,
                    "capacity": {"llm_occupied": 2, "embedding_occupied": 1},
                }
            ),
        )
        page.goto(url)
        entry = page.get_by_role("button", name="Administrator sign-in", exact=True)
        entry.wait_for(timeout=1500)
        entry.click()
        form = page.get_by_role("region", name="Administrator sign-in")
        key = form.get_by_label("API credential", exact=True)
        key.fill("synthetic-admin-key")
        form.get_by_role("button", name="Sign in", exact=True).click()
        settings = page.get_by_role("region", name="Configs", exact=True)
        mode = settings.get_by_label("Default recall mode", exact=True)
        mode.wait_for()
        assert mode.input_value() == "deep"
        target = settings.get_by_label("Chunk target (estimated tokens)", exact=True)
        budget = settings.get_by_label("Indexing generation budget (tokens)", exact=True)
        assert target.input_value() == "2048"
        assert budget.input_value() == ""
        batching = settings.get_by_label("Use conversation thresholds", exact=True)
        window = settings.get_by_label("Fixed window (seconds)", exact=True)
        idle = settings.get_by_label("Idle timeout (minutes)", exact=True)
        turns = settings.get_by_label("Maximum turns", exact=True)
        tokens = settings.get_by_label("Maximum batch size (estimated tokens)", exact=True)
        assert not batching.is_checked()
        assert window.input_value() == "180"
        assert abs(float(idle.input_value()) * 60 - 125) < 0.00001
        assert turns.input_value() == "30"
        assert tokens.input_value() == "100000"
        page.locator("#language").select_option("zh-CN")
        maximum = page.get_by_label("最大输入 Token", exact=True)
        assert maximum.input_value() == "1000000"
        maximum.fill("850000")
        page.locator("#language").select_option("en")
        settings.get_by_label("Refresh mode", exact=True).select_option("full")
        packing = settings.get_by_label("Evidence packing", exact=True)
        assert packing.input_value() == "standard"
        packing.select_option("compact")
        settings.get_by_label("Minimum refresh interval (seconds)", exact=True).fill("0")
        settings.get_by_label("Refresh after consolidation", exact=True).uncheck()
        settings.get_by_label("Refresh schedule (UTC cron)", exact=True).fill("0 3 * * *")
        batching.check()
        window.fill("120")
        turns.fill("25")
        tokens.fill("50000")
        mode.select_option("normal")
        target.fill("1600")
        budget.fill("250000")
        settings.get_by_role("button", name="Save changes", exact=True).click()
        page.get_by_text("Settings saved.", exact=True).wait_for()
        assert patches == [
            {
                "expected_revision": 1,
                "profile_max_input_tokens": 850000,
                "profile_refresh_mode": "full",
                "profile_evidence_packing": "compact",
                "profile_min_refresh_interval_seconds": 0,
                "profile_refresh_after_consolidation": False,
                "profile_refresh_cron": "0 3 * * *",
                "default_recall_level": "normal",
                "chunk_ingestion_target_estimated_tokens": 1600,
                "index_generation_token_budget": 250000,
                "conversation_batching_enabled": True,
                "conversation_batching_window_seconds": 120,
                "conversation_batching_max_turns": 25,
                "conversation_batching_max_estimated_tokens": 50000,
            }
        ]
        assert mode.input_value() == "normal"
        page.locator("#language").select_option("es")
        profile = page.locator("#operator-profile-fields")
        assert "Override active" not in profile.inner_text()
        assert "Inherit YAML" not in profile.locator(
            "[name=profile_max_output_tokens]"
        ).get_attribute("placeholder")
        page.locator("#language").select_option("en")
        assert packing.input_value() == "compact"
        settings.get_by_role("button", name="Reset Evidence packing").click()
        assert packing.input_value() == "standard"
        settings.get_by_role("button", name="Reset Maximum input tokens").click()
        after = settings.get_by_label("Refresh after consolidation", exact=True)
        cron = settings.get_by_label("Refresh schedule (UTC cron)", exact=True)
        settings.get_by_role("button", name="Reset Refresh after consolidation").click()
        assert not after.is_checked()  # A custom schedule suppresses the inherited trigger.
        cron.fill("")
        assert after.is_checked()
        cron.fill("0 3 * * *")
        assert not after.is_checked()
        with page.expect_response("**/v1/operator/memory-settings"):
            settings.get_by_role("button", name="Save changes").click()
        assert patches[-1] == {
            "expected_revision": 2,
            "profile_max_input_tokens": None,
            "profile_evidence_packing": None,
            "profile_refresh_after_consolidation": None,
        }
        page.get_by_role("button", name="Monitoring", exact=True).click()
        monitoring = page.get_by_role("region", name="Monitoring", exact=True)
        monitoring.get_by_text("Due now", exact=True).wait_for()
        assert monitoring.get_by_text("Connected", exact=True).is_visible()
        assert monitoring.get_by_text("42 s", exact=True).is_visible()
        failure = monitoring.locator(".detail-row", has_text="Recent failures")
        assert failure.get_by_text("1", exact=True).is_visible()
        assert not settings.is_visible()

        page.get_by_role("button", name="Model usage", exact=True).click()
        activity = page.get_by_role("region", name="Model usage", exact=True)
        activity.get_by_text("180", exact=True).wait_for()
        assert activity.get_by_text("91", exact=True).is_visible()
        page.get_by_role("button", name="Configuration", exact=True).click()
        assert budget.input_value() == "250000"
        settings.get_by_role(
            "button", name="Reset Indexing generation budget (tokens) to YAML default"
        ).click()
        idle.fill("2.05")
        settings.get_by_role(
            "button", name="Reset Use conversation thresholds to YAML default"
        ).click()
        assert not batching.is_checked()
        settings.get_by_role("button", name="Save changes", exact=True).click()
        page.get_by_text("Settings saved.", exact=True).wait_for()
        assert patches[-1] == {
            "expected_revision": 3,
            "index_generation_token_budget": None,
            "conversation_batching_enabled": None,
            "conversation_batching_idle_seconds": 123,
        }
        assert budget.input_value() == ""

        page.get_by_role("button", name="Sign out", exact=True).click()
        assert not settings.is_visible()
        assert not session_requests
        assert entry.is_visible()
    finally:
        context.close()


def test_user_reads_effective_defaults_and_can_use_or_override_server_mode(inspector_browser):
    browser, url = inspector_browser
    recall_requests = []
    patches = []
    baseline = {
        "default_recall_level": "normal",
        "fast.context_max_tokens": 1800,
        "normal.context_max_tokens": 2700,
        "deep.context_max_tokens": 3600,
        "query_entity_boost": 0.5,
        "normal.entity_semantic_graph": "corroborated",
        "deep.entity_semantic_graph": "corroborated",
        "fast.max_results": 10,
        "normal.max_results": 20,
        "deep.max_results": 30,
        "fast.personal_evidence_candidates": 0,
        "normal.rerank_candidates": None,
        "normal_arm_weights.graph": 0.1,
    }
    overrides = {"normal.rerank_candidates": 10}

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"features": {"operator_memory_settings": False}})
        elif path == "/v1/users/alice/retrieval-settings":
            if route.request.method == "PATCH":
                if len(patches) == 2:
                    route.fulfill(status=409, json={"detail": {"code": "MemorySettingsConflict"}})
                    return
                patch = route.request.post_data_json
                patches.append(patch)
                for key, value in patch["overrides"].items():
                    if value is None:
                        overrides.pop(key)
                    else:
                        overrides[key] = value
            route.fulfill(
                json={
                    "revision": len(patches),
                    "baseline": baseline,
                    "overrides": overrides,
                    "effective": baseline | overrides,
                }
            )
        elif path == "/v1/recall":
            payload = route.request.post_data_json
            recall_requests.append(payload)
            mode = payload.get("recall_level", "normal")
            route.fulfill(
                json={
                    "items": [],
                    "context": f"Context from {mode}",
                    "context_tokens": 3,
                    "diagnostics": {"recall_level": mode},
                }
            )
        elif path in {"/v1/users/alice/memories", "/v1/users/alice/resources"}:
            route.fulfill(json={"items": [], "next_after": None})
        elif path == "/v1/users/alice/memory-stats":
            route.fulfill(json={"resource_count": 0})
        elif path == "/v1/users/alice/profile":
            route.fulfill(json={"profile_revision": None, "updated_at": None})
        elif path == "/v1/users/alice/library-settings":
            route.fulfill(status=404, json={})
        else:
            raise AssertionError(f"Unexpected request: {path}")

    context = browser.new_context(locale="en-US", viewport={"width": 320, "height": 844})
    try:
        page = context.new_page()
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/v1/**", respond)
        page.goto(url)
        assert not page.get_by_role("button", name="Operator sign-in").is_visible()
        page.get_by_label("User ID", exact=True).fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.get_by_role("button", name="Configs", exact=True).click()
        settings = page.get_by_role("region", name="Configs", exact=True)
        default_mode = settings.get_by_label("Default recall mode", exact=True)
        assert default_mode.input_value() == "normal"
        assert default_mode.locator("option").all_text_contents() == ["Fast", "Normal", "Deep"]
        for mode, tokens in (("Fast", "1800"), ("Normal", "2700"), ("Deep", "3600")):
            group = settings.locator(f'details:has([name="{mode.lower()}.max_results"])')
            summary = group.locator("summary")
            assert summary.inner_text() == f"{mode} retrieval settings"
            control = settings.get_by_label(f"{mode} context budget (tokens)", exact=True)
            assert control.is_hidden()
            summary.click()
            assert control.is_visible()
            assert control.input_value() == tokens
            control.fill("5000")
            group.get_by_role("button", name=f"Reset {mode} context budget (tokens)").click()
            assert control.input_value() == tokens
            summary.click()
        assert not settings.locator('[name*="personal_evidence"]').count()
        for tier in ("normal", "deep"):
            graph = settings.locator(f'[name="{tier}.entity_semantic_graph"]')
            assert graph.input_value() == "corroborated"
        budget = settings.get_by_label("Normal context budget (tokens)", exact=True)
        assert budget.input_value() == "2700"
        graph = settings.locator('[name="normal.entity_semantic_graph"]')
        assert graph.input_value() == "corroborated"
        normal_settings = settings.locator("summary", has_text="Normal")
        normal_settings.click()
        graph.select_option("light")
        budget.fill("")
        reset = settings.get_by_role(
            "button", name="Reset Normal context budget (tokens) to server default"
        )
        assert reset.is_enabled()
        reset.click()
        assert budget.input_value() == "2700"
        budget.fill("3200")
        mode = settings.get_by_label("Default recall mode", exact=True)
        mode.select_option("deep")
        settings.get_by_text("Ranking weights", exact=True).click()
        weight = settings.locator('[name="normal_arm_weights.graph"]')
        weight.fill("0")
        assert not weight.evaluate("field => field.checkValidity()")
        weight.fill("0.1")
        settings.get_by_text("Shared retrieval settings", exact=True).click()
        settings.locator('[name="query_entity_boost"]').fill("0")
        settings.get_by_role("button", name="Save changes").click()
        page.get_by_text("Settings saved.", exact=True).wait_for()
        assert patches == [
            {
                "expected_revision": 0,
                "overrides": {
                    "normal.context_max_tokens": 3200,
                    "normal.entity_semantic_graph": "light",
                    "default_recall_level": "deep",
                    "query_entity_boost": 0,
                },
            }
        ]
        assert budget.input_value() == "3200"
        assert graph.input_value() == "light"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        settings.get_by_role("button", name="Reset all").click()
        assert budget.input_value() == "2700"
        assert graph.input_value() == "corroborated"
        assert mode.input_value() == "normal"
        with page.expect_response("**/retrieval-settings"):
            settings.get_by_role("button", name="Save changes").click()
        assert patches[-1] == {
            "expected_revision": 1,
            "overrides": {
                "normal.context_max_tokens": None,
                "normal.entity_semantic_graph": None,
                "default_recall_level": None,
                "query_entity_boost": None,
                "normal.rerank_candidates": None,
            },
        }

        normal_settings.click()
        budget.fill("4500")
        save = settings.get_by_role("button", name="Save changes")
        save.click()
        page.get_by_text(
            "Settings changed on the server. Reload settings before saving again."
        ).wait_for()
        budget.fill("4100")
        assert save.is_disabled()
        settings.get_by_role("button", name="Reload settings").click()
        normal_settings.click()
        assert budget.input_value() == "2700"
        budget.fill("3200")
        assert save.is_enabled()

        page.get_by_role("button", name="Retrieve", exact=True).click()
        mode = page.get_by_label("Retrieval mode", exact=True)
        assert mode.locator("option:checked").inner_text() == "Fast"
        inherited = mode.locator('option[value=""]')
        playwright.expect(inherited).to_have_text("Normal · Use collection default")
        page.locator("#query").fill("Find a supported item")
        page.get_by_role("button", name="Retrieve evidence", exact=True).click()
        detail = page.locator("#detail")
        detail.get_by_text("Context from fast", exact=True).wait_for()
        assert recall_requests[-1]["recall_level"] == "fast"

        mode.select_option("")
        page.get_by_role("button", name="Retrieve evidence", exact=True).click()
        detail.get_by_text("Context from normal", exact=True).wait_for()
        assert detail.get_by_text("normal", exact=True).is_visible()
        assert "recall_level" not in recall_requests[-1]

        mode.select_option("deep")
        page.get_by_role("button", name="Retrieve evidence", exact=True).click()
        detail.get_by_text("Context from deep", exact=True).wait_for()
        assert recall_requests[-1]["recall_level"] == "deep"

        page.get_by_role("button", name="Memories", exact=True).click()
        page.get_by_label("Filter loaded items").fill("Find a supported item")
        page.locator("#search-form button").click()
        detail.get_by_text("Context from fast", exact=True).wait_for()
        assert recall_requests[-1]["recall_level"] == "fast"
        assert not errors
    finally:
        context.close()


def test_retrieve_keeps_manual_selection_when_collection_default_arrives_late(inspector_browser):
    browser, url = inspector_browser
    pending = []
    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", lambda route: route.fulfill(json={"items": []}))
        page.route("**/retrieval-settings", lambda route: pending.append(route))
        page.goto(url + "?view=retrieve")
        page.locator("#user").fill("alice")
        with page.expect_request("**/retrieval-settings"):
            page.locator("#connect-form button").click()
        mode = page.locator("#recall-level")
        inherited = mode.locator('option[value=""]')
        mode.select_option("normal")
        pending.pop().fulfill(
            json={
                "baseline": {"default_recall_level": "fast"},
                "effective": {"default_recall_level": "deep"},
            }
        )
        playwright.expect(inherited).to_have_text("Deep · Use collection default")
        assert mode.input_value() == "normal"
        page.locator("#language").select_option("zh-CN")
        assert inherited.text_content() == "深度 · 使用记忆集合默认值"
        page.locator('[data-view="memories"]').click()
        with page.expect_request("**/retrieval-settings"):
            page.locator('[data-view="retrieve"]').click()
        playwright.expect(inherited).to_have_text("正在加载设置… · 使用记忆集合默认值")
        pending.pop().fulfill(status=503, json={})
        playwright.expect(inherited).to_have_text("未知 · 使用记忆集合默认值")
        assert mode.input_value() == "normal"


def test_user_reload_settings_only_appears_after_conflict_or_load_failure(inspector_browser):
    browser, url = inspector_browser
    reads = iter(["normal", None, "fast"])

    def respond(route):
        if route.request.method == "PATCH":
            route.fulfill(status=409, json={"detail": {"code": "MemorySettingsConflict"}})
            return
        mode = next(reads)
        if mode is None:
            route.fulfill(status=503, json={})
            return
        defaults = {"default_recall_level": mode}
        route.fulfill(
            json={"baseline": defaults, "effective": defaults, "overrides": {}, "revision": 0}
        )

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(4000)
        page.route("**/v1/**", lambda route: route.fulfill(json={"items": []}))
        page.route("**/retrieval-settings", respond)
        page.goto(url + "?view=configs")
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        settings = page.get_by_role("region", name="Configs", exact=True)
        mode = settings.get_by_label("Default recall mode", exact=True)
        reload_settings = settings.get_by_role("button", name="Reload settings", exact=True)
        save = settings.get_by_role("button", name="Save changes", exact=True)
        assert mode.input_value() == "normal"
        assert reload_settings.is_hidden()
        mode.select_option("deep")
        assert reload_settings.is_hidden()
        save.click()
        reload_settings.wait_for()
        assert save.is_disabled()
        assert mode.input_value() == "deep"
        reload_settings.click()
        settings.get_by_text("Server settings are unavailable.", exact=True).wait_for()
        reload_settings.click()
        assert mode.input_value() == "fast"
        assert reload_settings.is_hidden()


def test_operator_saves_and_resets_settings_with_an_independent_credential(inspector_browser):
    browser, url = inspector_browser
    baseline = {
        "default_recall_level": "fast",
        "fast_context_max_tokens": 2**53,
        "normal_context_max_tokens": 2700,
        "deep_context_max_tokens": 3600,
    }
    overrides = {"deep_context_max_tokens": 3900}
    patches = []
    operator_headers = []
    pending_reads = []
    pause_operator_read = False

    def snapshot():
        return {
            "revision": 7 if not patches else 8 if len(patches) == 1 else 9,
            "baseline": baseline,
            "overrides": overrides,
            "effective": baseline | overrides,
        }

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"features": {"operator_memory_settings": True}})
            return
        assert path == "/v1/operator/memory-settings"
        operator_headers.append(route.request.headers)
        if pause_operator_read:
            pending_reads.append(route)
            return
        if route.request.method == "PATCH":
            patch = route.request.post_data_json
            patches.append(patch)
            if len(patches) == 1:
                route.fulfill(status=409, json={"detail": {"code": "MemorySettingsConflict"}})
                return
            overrides["default_recall_level"] = "deep"
            overrides.pop("deep_context_max_tokens")
        route.fulfill(json=snapshot())

    context = browser.new_context(locale="en-US", viewport={"width": 320, "height": 844})
    try:
        page = context.new_page()
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/v1/**", respond)
        page.goto(url)
        page.get_by_role("button", name="Operator sign-in", exact=True).click()
        key = page.get_by_label("Operator credential", exact=True)
        key.fill("synthetic-operator-key")
        page.get_by_role("button", name="Sign in", exact=True).click()
        settings = page.get_by_role("region", name="Configs", exact=True)
        mode = settings.get_by_label("Default recall mode", exact=True)
        budget = settings.get_by_label("Deep context budget (tokens)", exact=True)
        save = settings.get_by_role("button", name="Save changes", exact=True)
        mode.select_option("normal")
        assert budget.input_value() == "3900"
        save.click()
        page.get_by_role("status").get_by_text("Settings changed", exact=False).wait_for()
        assert not save.is_enabled()
        assert mode.input_value() == "normal"
        assert patches == [{"expected_revision": 7, "default_recall_level": "normal"}]

        settings.get_by_role("button", name="Reload settings", exact=True).click()
        page.get_by_role("status").get_by_text("Settings loaded.", exact=True).wait_for()
        mode.select_option("deep")
        settings.get_by_role("button", name="Reset Deep context budget (tokens)").click()
        assert budget.input_value() == "3600"
        save.click()
        page.get_by_role("status").get_by_text("Settings saved.", exact=True).wait_for()
        assert patches[-1] == {
            "expected_revision": 8,
            "default_recall_level": "deep",
            "deep_context_max_tokens": None,
        }
        assert mode.input_value() == "deep"
        assert not page.get_by_role("button", name="Memories", exact=True).is_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#language").select_option("zh-CN")
        assert page.get_by_label("默认召回模式", exact=True).input_value() == "deep"
        page.locator("#language").select_option("en")
        assert all(
            headers.get("authorization") == "Bearer synthetic-operator-key"
            for headers in operator_headers
        )
        assert all(
            "x-oam-user" not in headers and "x-oam-tenant" not in headers
            for headers in operator_headers
        )
        assert not page.evaluate(
            "key => JSON.stringify({...localStorage, ...sessionStorage}).includes(key)",
            "synthetic-operator-key",
        )

        page.get_by_role("button", name="Sign out", exact=True).click()
        assert not settings.is_visible()
        page.get_by_role("button", name="Operator sign-in", exact=True).click()
        assert key.input_value() == ""

        pause_operator_read = True
        key.fill("synthetic-operator-key")
        with page.expect_request("**/v1/operator/memory-settings"):
            page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("button", name="Personal memory sign-in", exact=True).click()
        with page.expect_response("**/v1/operator/memory-settings") as response:
            pending_reads[0].fulfill(json=snapshot())
        response.value.finished()
        assert page.get_by_label("User ID", exact=True).is_visible()
        assert not settings.is_visible()
        assert not errors
    finally:
        context.close()


def test_collection_editor_distinguishes_saved_limits_from_effective_limits(inspector_browser):
    browser, url = inspector_browser
    baseline = {"fast.max_results": 88, "fast.fused_candidates": 100, "rrf_k": 60}
    overrides = {"fast.max_results": 120}
    patches = []

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(json={"features": {}})
        elif path == "/v1/users/alice/retrieval-settings":
            if route.request.method == "PATCH":
                changes = route.request.post_data_json["overrides"]
                patches.append(changes)
                overrides.update(changes)
            effective = baseline | overrides
            effective["fast.max_results"] = min(
                effective["fast.max_results"], effective["fast.fused_candidates"]
            )
            route.fulfill(
                json={
                    "revision": len(patches),
                    "baseline": baseline,
                    "overrides": overrides,
                    "effective": effective,
                }
            )
        elif path == "/v1/users/alice/memory-stats":
            route.fulfill(json={"resource_count": 0})
        elif path == "/v1/users/alice/profile":
            route.fulfill(json={"profile_revision": None, "updated_at": None})
        else:
            route.fulfill(json={"items": [], "next_after": None})

    page = browser.new_page(locale="en-US")
    try:
        page.set_default_timeout(4000)
        page.route("**/v1/**", respond)
        page.goto(url + "?view=configs")
        page.locator("#user").fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.locator("summary", has_text="Fast").click()
        limit = page.locator('[name="fast.max_results"]')
        assert limit.input_value() == "120"
        assert page.get_by_text("Effective limit · 100", exact=True).is_visible()
        page.locator("summary", has_text="Shared retrieval settings").click()
        page.locator('[name="rrf_k"]').fill("70")
        save = page.locator(".retrieval-actions button[type=submit]")
        with page.expect_response("**/retrieval-settings"):
            save.click()
        page.get_by_text("Settings saved.", exact=True).wait_for()
        assert patches == [{"rrf_k": 70}]
        page.locator("summary", has_text="Fast").click()
        page.locator('[name="fast.fused_candidates"]').fill("110")
        save.click()
        page.get_by_text(
            "Maximum results and rerank candidates cannot exceed fused candidates."
        ).wait_for()
        limit.fill("100")
        with page.expect_response("**/retrieval-settings"):
            save.click()
        assert patches[-1] == {"fast.fused_candidates": 110, "fast.max_results": 100}
    finally:
        page.close()


def test_user_settings_localize_field_names_except_short_identifiers(inspector_browser):
    browser, url = inspector_browser
    baseline = {
        "rrf_k": 60,
        "lexical_ranking": "whole_query",
        "resource_document_guidance": False,
        "adjacent_user_context": True,
        "adjacent_user_context_max_chars": 1000,
        "causal_graph": True,
        "fast.context_max_tokens": 1800,
        "fast.max_results": 8,
        "fast.fused_candidates": 100,
        "fast.entity_semantic_graph": "off",
        "fast.channel_candidates": 10,
        "fast.temporal_nodes": 10,
        "fast.source_seed_results": 5,
        "fast.personal_evidence_candidates": 0,
    }

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(
                json={
                    "features": {},
                    "limits": {
                        "profile": {
                            "enabled": True,
                            "max_input_tokens": 1000000,
                            "evidence_packing": "compact",
                            "max_memory_tokens": 32768,
                        }
                    },
                }
            )
        elif path == "/v1/users/alice/retrieval-settings":
            route.fulfill(
                json={"revision": 0, "baseline": baseline, "overrides": {}, "effective": baseline}
            )
        elif path == "/v1/users/alice/memory-stats":
            route.fulfill(json={"resource_count": 0})
        elif path == "/v1/users/alice/profile":
            route.fulfill(json={"profile_revision": None, "updated_at": None})
        else:
            route.fulfill(json={"items": [], "next_after": None})

    page = browser.new_page(locale="en-US")
    try:
        page.set_default_timeout(4000)
        page.route("**/v1/**", respond)
        page.goto(url + "?view=configs")
        page.locator("#user").fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        page.locator("#language").select_option("zh-CN")
        playwright.expect(page.get_by_role("button", name="配置", exact=True)).to_be_visible()
        playwright.expect(page.get_by_role("region", name="配置", exact=True)).to_be_visible()
        defaults = page.locator("#profile-defaults")
        defaults.locator("summary").click()
        playwright.expect(defaults.get_by_text("最大输入 Token", exact=True)).to_be_visible()
        assert "1000000" in defaults.inner_text()
        assert "证据打包方式" in defaults.inner_text() and "紧凑" in defaults.inner_text()
        assert not defaults.locator("input, textarea, select").count()
        form = page.locator("form.retrieval-settings")
        form.locator("summary", has_text="共享检索设置").click()
        form.locator("summary", has_text="快速检索设置").click()
        for label in (
            "RRF k",
            "词法排序",
            "资源文档引导",
            "相邻用户上下文",
            "因果图",
            "实体语义图谱",
            "各通道候选数",
            "融合候选数",
            "时间节点数",
            "来源种子结果数",
            "最大结果数",
            "快速模式上下文预算（token）",
        ):
            playwright.expect(form.get_by_label(label, exact=True)).to_be_visible()
        assert not form.get_by_text("Lexical ranking", exact=True).count()
        assert not form.get_by_text("Max results", exact=True).count()
    finally:
        page.close()


def test_configs_place_read_only_system_settings_after_profile_defaults(inspector_browser):
    browser, url = inspector_browser
    baseline = {"default_recall_level": "fast"}
    library = {
        "indexing_mode": "light",
        "generate_abstract": True,
        "pdf_markdown_method": "local",
    }

    def respond(route):
        path = urlparse(route.request.url).path
        if path == "/v1/capabilities":
            route.fulfill(
                json={
                    "auth_mode": "api_key",
                    "features": {},
                    "limits": {
                        "profile": {"enabled": True, "max_input_tokens": 1000000},
                        "index": {"embedding_dimensions": 1024},
                        "resource": {},
                    },
                    "models": {
                        "vlm": {"model": "gpt-5.6-luna", "protocol": "openai_chat"},
                        "embedding": {
                            "model": "google/embeddinggemma-2",
                            "protocol": "openai_compatible",
                            "modalities": ["text", "image"],
                        },
                    },
                }
            )
        elif path == "/v1/users/alice/retrieval-settings":
            route.fulfill(
                json={"revision": 0, "baseline": baseline, "overrides": {}, "effective": baseline}
            )
        elif path == "/v1/users/alice/library-settings":
            route.fulfill(
                json={
                    "revision": 0,
                    "can_write": True,
                    "baseline": library,
                    "effective": library,
                    "overrides": {},
                }
            )
        elif path == "/v1/users/alice/memory-stats":
            route.fulfill(json={"resource_count": 0})
        else:
            route.fulfill(json={"items": [], "next_after": None})

    page = browser.new_page(locale="en-US")
    try:
        page.set_default_timeout(4000)
        page.route("**/v1/**", respond)
        page.goto(url + "?view=configs")
        page.locator("#user").fill("alice")
        page.get_by_role("button", name="Connect", exact=True).click()
        panels = (
            page.locator("#detail > div:first-child form.retrieval-settings"),
            page.locator("#library-settings"),
            page.locator("#profile-defaults"),
            page.locator("#system-settings"),
        )
        playwright.expect(panels[-1]).to_be_visible()
        boxes = [panel.bounding_box() for panel in panels]
        assert all(boxes)
        assert [box["y"] for box in boxes] == sorted(box["y"] for box in boxes)
        for panel in panels[2:]:
            panel.locator("summary").click()
            assert not panel.locator("input, textarea, select, button").count()
        system = panels[-1]
        text = system.inner_text()
        for expected in (
            "VLM model",
            "Embedding model",
            "gpt-5.6-luna",
            "openai_chat",
            "google/embeddinggemma-2",
            "openai_compatible",
            "1024",
            "Modalities",
            "Text, Image",
        ):
            assert expected in text
        assert system.get_by_text("Configured", exact=True).count() == 2
        assert not system.get_by_text("Not configured", exact=True).count()
        vlm_group = system.get_by_role("heading", name="VLM model", exact=True).locator("xpath=..")
        embedding_group = system.get_by_role("heading", name="Embedding model", exact=True).locator(
            "xpath=.."
        )
        for group in (vlm_group, embedding_group):
            for label in ("Model", "Protocol", "Status"):
                assert group.get_by_text(label, exact=True).count() == 1
        assert embedding_group.get_by_text("Modalities", exact=True).count() == 1
        assert embedding_group.get_by_text("Embedding dimension", exact=True).count() == 1
        assert embedding_group.get_by_text("Text, Image", exact=True).count() == 1
        assert embedding_group.get_by_text("1024", exact=True).count() == 1
        assert vlm_group.get_by_text("Modalities", exact=True).count() == 0
        assert vlm_group.get_by_text("Embedding dimension", exact=True).count() == 0
    finally:
        page.close()
