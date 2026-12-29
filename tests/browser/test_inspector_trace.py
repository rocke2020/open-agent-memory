"""Drill into a single recorded search without rerunning it."""

import json

from test_inspector_languages import inspector_browser as inspector_browser
from test_inspector_ui import playwright, stub_operator_discovery


def test_retrieve_trace_follows_candidates_and_handles_unavailable_records(inspector_browser):
    browser, url = inspector_browser
    searches = []
    reads = []
    evidence = "The lead author appears on page one."
    missing = "This related <b>report</b> did not fit."
    result = {
        "trace_id": "record-1",
        "items": [{"unit_id": "a", "text": evidence, "kind": "passage", "citations": []}],
        "context": "Answer context [1]",
        "context_tokens": 8,
        "diagnostics": {
            "recall_level": "normal",
            "timing_ms": {"dense": 12.34, "total": 96.7},
            "context_budget": {
                "used": 8,
                "limit": 20,
                "omitted_ids": ["a"],
                "omission_reasons": {
                    "b": "context_or_result_limit",
                    "a": "missing_or_invalid_source_support",
                },
            },
        },
    }
    decisions = {
        "arms": {"dense": ["a", "b"], "lexical": ["b"], "graph": []},
        "fusion": [
            {
                "unit_id": "b",
                "score": 0.032,
                "contributions": [
                    {"arm": "dense", "rank": 2, "score": 0.015},
                    {"arm": "lexical", "rank": 1, "score": 0.017},
                ],
            },
            {"unit_id": "a", "score": 0.016, "contributions": []},
        ],
        "rerank_scores": {"b": 0.13, "a": 0.91},
        "diagnostics": result["diagnostics"],
    }

    def respond(route):
        if route.request.url.endswith("/recall"):
            searches.append(route.request.post_data_json["query"])
            route.fulfill(json=result)
        elif route.request.url.endswith("/users/alice/debug/traces/record-1"):
            reads.append(route.request.url)
            if len(reads) == 1:
                route.fulfill(
                    json={
                        "status": "recorded",
                        "decisions": decisions,
                        "candidate_previews": {"b": missing},
                    }
                )
            elif len(reads) == 2:
                route.fulfill(json={"status": "policy_redacted"})
            elif len(reads) == 3:
                route.fulfill(status=404, json={"detail": {"code": "UserUnavailable"}})
            else:
                route.fulfill(json={"status": "recorded", "decisions": decisions})
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US", viewport={"width": 1520, "height": 950}) as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/v1/**", respond)
        stub_operator_discovery(page)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("Who wrote the report?")
        page.locator("#search-form button").click()
        detail = page.locator("#detail")
        detail.get_by_text("Answer context [1]").wait_for()
        assert not reads
        trace = page.get_by_role("button", name="Trace", exact=True)
        trace.click()
        methods = detail.locator(".trace-methods > details")
        playwright.expect(methods).to_have_count(3, timeout=3000)
        assert len({item.bounding_box()["y"] for item in methods.all()}) == 1
        assert "12.3 ms" in methods.first.inner_text()
        assert "0" in methods.last.locator("summary").inner_text()
        assert missing in methods.first.inner_text()
        assert "0.015" in methods.first.inner_text()
        assert not detail.locator("b").count()
        detail.get_by_text("Rank fusion (RRF)", exact=True).click()
        assert "0.032" in detail.inner_text()
        assert "Semantic · Memories #2" in detail.inner_text()
        assert "Keyword · Memories #1" in detail.inner_text()
        detail.get_by_text("Reranker scores", exact=True).click()
        assert "0.91" in detail.inner_text()
        assert "8 / 20" in detail.inner_text()
        assert "Context or result limit" in detail.inner_text()
        detail.get_by_text("Omitted candidates", exact=True).click()
        omitted = detail.locator("details").filter(
            has=page.get_by_text("Omitted candidates", exact=True)
        )
        assert missing in omitted.inner_text()
        assert evidence not in omitted.inner_text()
        search = detail.get_by_role("searchbox")
        search.fill("related")
        assert evidence not in methods.first.inner_text()
        assert missing in methods.first.inner_text()
        assert methods.first.locator(".trace-rank:visible").inner_text() == "2"
        page.locator("#language").select_option("zh-CN")
        search.clear()
        assert "结果 #1" in methods.first.inner_text()
        page.set_viewport_size({"width": 360, "height": 780})
        page.locator("#language").select_option("zh-CN")
        page.emulate_media(color_scheme="dark")
        assert "语义" in methods.first.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#language").select_option("en")
        page.get_by_role("button", name="JSON", exact=True).click()
        assert json.loads(detail.locator("pre").inner_text())["decisions"] == decisions
        trace.click()
        assert len(reads) == 1
        methods.first.get_by_text(evidence, exact=True).click()
        detail.get_by_text("Retrieved passage", exact=True).wait_for()
        trace.click()
        detail.get_by_text("Hidden by current policy").wait_for()
        assert missing not in detail.inner_text()
        page.get_by_role("button", name="Context", exact=True).click()
        detail.get_by_text("Answer context [1]").wait_for()
        trace.click()
        detail.get_by_text("UserUnavailable", exact=False).wait_for()
        assert len(reads) == 3
        assert searches == ["Who wrote the report?"]
        page.locator('[data-view="memories"]').click()
        page.locator("#query").fill("Another report")
        page.locator("#search-form button").click()
        detail.get_by_text("Answer context [1]").wait_for()
        detail.get_by_role("button", name="Explain this search").click()
        assert json.loads(detail.locator("pre").inner_text()) == decisions
        assert not errors


def test_config_keeps_personal_evidence_experimental_but_trace_reports_it(inspector_browser):
    browser, url = inspector_browser
    hidden = {f"{mode}.personal_evidence_candidates": 3 for mode in ("fast", "normal", "deep")}
    settings = {
        "revision": 1,
        "baseline": {**hidden, "normal_arm_weights.dense": 1},
        "effective": {**hidden, "normal_arm_weights.dense": 2},
        "overrides": {**hidden, "normal_arm_weights.dense": 2},
    }
    changes = []
    pending = []

    def respond(route):
        if route.request.url.endswith("/retrieval-settings"):
            if route.request.method == "PATCH":
                changes.append(route.request.post_data_json["overrides"])
            route.fulfill(json=settings)
        elif route.request.url.endswith("/recall"):
            if pending:
                route.fulfill(status=503, json={"detail": {"code": "RecallUnavailable"}})
            else:
                route.fulfill(json={"trace_id": "t", "items": [], "context_tokens": 0})
        elif route.request.url.endswith("/debug/traces/t"):
            pending.append(route)
        else:
            route.fulfill(json={"items": []})

    with browser.new_context(locale="en-US") as context:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route("**/v1/**", respond)
        stub_operator_discovery(page, default_mode=None)
        page.goto(url)
        page.locator("#user").fill("alice")
        page.locator("#connect-form button").click()
        page.locator('[data-view="configs"]').click()
        form = page.locator(".retrieval-settings")
        form.wait_for()
        assert form.locator('[name*="personal_evidence"]').count() == 0
        form.get_by_text("Ranking weights", exact=True).click()
        assert form.get_by_label("Semantic", exact=True).input_value() == "2"
        form.get_by_role("button", name="Reset all", exact=True).click()
        with page.expect_response("**/retrieval-settings"):
            form.get_by_role("button", name="Save changes", exact=True).click()
        assert changes == [{"normal_arm_weights.dense": None}]
        page.locator('[data-view="retrieve"]').click()
        page.locator("#query").fill("Who wrote the report?")
        page.locator("#search-form button").click()
        with page.expect_request("**/debug/traces/t"):
            page.get_by_role("button", name="Trace", exact=True).click()
        page.locator("#query").fill("Another question")
        page.locator("#search-form button").click()
        page.get_by_text("Retrieval is currently unavailable (RecallUnavailable).").wait_for()
        pending[0].fulfill(
            json={
                "status": "recorded",
                "decisions": {
                    "arms": {
                        name: [name + "-hit"]
                        for name in (
                            "graph",
                            "temporal",
                            "lexical",
                            "dense",
                            "resource_page_lexical",
                            "resource_page_dense",
                            "personal_evidence",
                        )
                    },
                    "diagnostics": {"search_config": {"personal_evidence_candidates": 3}},
                },
            }
        )
        headers = page.locator(".trace-methods summary span strong")
        playwright.expect(headers).to_have_text(
            [
                "Semantic · Memories",
                "Keyword · Memories",
                "Graph",
                "Temporal",
                "Semantic · Library",
                "Keyword · Library",
                "personal_evidence",
            ],
            timeout=3000,
        )
        methods = page.locator(".trace-methods > details")
        for index, arm in [
            (0, "dense"),
            (1, "lexical"),
            (4, "resource_page_dense"),
            (5, "resource_page_lexical"),
        ]:
            method = methods.nth(index)
            assert method.locator(".trace-preview").inner_text() == f"{arm}-hit"
            hint = method.locator("summary").get_attribute("title")
            if index < 2:
                assert "Library passages" in hint
            else:
                assert "whole Library pages" in hint and "Memories" in hint
        assert "personal_evidence-hit" in page.locator("#detail").inner_text()
        page.locator("#language").select_option("zh-CN")
        assert headers.first.inner_text() == "语义 · 记忆"
        assert headers.nth(5).inner_text() == "关键词 · 资料库"
        assert "资料库片段" in methods.first.locator("summary").get_attribute("title")
        assert "整页" in methods.nth(5).locator("summary").get_attribute("title")
