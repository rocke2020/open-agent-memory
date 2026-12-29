"""Navigate Insights and stored memory connections in the bundled browser UI."""

import json
import re
from functools import partial
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlparse

import pytest
from test_inspector_ui import WEB, QuietHandler, playwright, stub_operator_discovery


@pytest.mark.parametrize("recall_level", ["fast", "normal", "deep"])
def test_insights_entities_and_memory_connections(tmp_path, recall_level):
    (tmp_path / "ui").symlink_to(WEB, target_is_directory=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(tmp_path)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fact = {
        "unit_id": "unit-one",
        "memory_id": "one",
        "kind": "fact",
        "origin": "chat",
        "text": "Alice joined Atlas after its funding round.",
        "citations": [{"source_id": "chat-one", "source_version": 1, "passage_id": "p1"}],
        "supports": [],
        "affected_insight_ids": [],
    }
    peer = {**fact, "unit_id": "unit-two", "memory_id": "two", "text": "Atlas raised funding."}
    insight = {
        **fact,
        "unit_id": "unit-insight",
        "memory_id": None,
        "insight_id": "insight-one",
        "kind": "insight",
        "insight_revision": 2,
        "subtype": "projects",
        "text": "Alice is building Atlas.",
        "title": "Atlas 项目进展",
        "locator": {"title": "Atlas 项目进展", "retrieval_text": "Atlas project latest progress"},
        "supports": [{"memory_id": "one"}],
    }
    detail = {
        **fact,
        "entities": [
            {"entity_id": "alice", "name": "Alice", "mention": "Alice"},
            {"entity_id": "atlas", "name": "Atlas", "mention": "Atlas"},
        ],
        "relationships": [
            {**peer, "memory_kind": "fact", "kind": "caused_by", "direction": "outgoing"},
            {**peer, "memory_kind": "fact", "kind": "updates", "direction": "incoming"},
            {
                **peer,
                "memory_kind": "fact",
                "kind": "temporal",
                "time_basis": "event",
                "gap_seconds": 86400,
                "direction": "undirected",
            },
            {
                **peer,
                "memory_kind": "fact",
                "kind": "shared_entity",
                "entity_id": "atlas",
                "entity_name": "Atlas",
                "direction": "undirected",
            },
        ],
        "relationships_truncated": False,
    }
    pending = []
    for number in range(3, 10):
        detail["relationships"].append(
            {
                "memory_id": str(number),
                "memory_kind": "fact",
                "kind": "semantic",
                "direction": "outgoing",
                "text": f"Related event {number} describes a completed publication and its "
                "verification, including the original source references and project details.",
            }
        )
    pause_detail = False
    pause_trace = False
    pending_traces = []
    fail_retrieval = False
    retrievals = []
    diagnostics = {"partial": True, "readiness": "partial", "degraded": []}

    def respond(route):
        parsed = urlparse(route.request.url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/recall"):
            retrievals.append(json.loads(route.request.post_data))
            if fail_retrieval:
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps({"detail": {"code": "RecallUnavailable"}}),
                )
                return
            data = {
                "items": [fact, insight],
                "context": "Alice joined Atlas [1].",
                "context_tokens": 8,
                "diagnostics": diagnostics,
                "trace_id": "trace-one",
            }
        elif parsed.path.endswith("/debug/traces/trace-one"):
            if pause_trace:
                pending_traces.append(route)
                return
            data = {"status": "recorded", "decisions": {"diagnostics": diagnostics}}
        elif parsed.path.endswith("/memories"):
            items = [insight] if query.get("memory_type") == ["insight"] else [fact, peer]
            data = {"items": items, "next_after": None}
        elif parsed.path.endswith("/memories/one"):
            if pause_detail:
                pending.append(route)
                return
            data = detail
        elif parsed.path.endswith("/memories/two"):
            data = {
                **peer,
                "entities": [],
                "relationships": [
                    {**fact, "memory_kind": "fact", "kind": "updates", "direction": "outgoing"}
                ],
            }
        elif parsed.path.endswith("/memories/insight-one"):
            data = {**insight, "entities": [], "relationships": []}
        elif parsed.path.endswith("/evidence/chat-one"):
            data = {
                "original": {
                    "messages": [{"role": "user", "content": "I joined Atlas after funding."}]
                }
            }
        elif parsed.path.endswith("/resources"):
            data = {"items": [], "next_after": None}
        elif parsed.path.endswith("/profile"):
            data = {"profile_revision": None, "updated_at": None}
        else:
            raise AssertionError(f"Unexpected request: {route.request.url}")
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    try:
        with playwright.sync_playwright() as api, api.chromium.launch(headless=True) as browser:
            context = browser.new_context(locale="en-US")
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(5000)
            page.route("**/v1/**", respond)
            stub_operator_discovery(page)
            try:
                page.goto(f"http://127.0.0.1:{server.server_port}/ui/")
                page.locator("#user").fill("alice")
                page.locator("#connect-form button").click()
                page.get_by_role("button", name="Insights", exact=True).click()
                page.locator("#item-list .list-item").wait_for()
                assert page.locator("#item-list .list-item").count() == 1
                assert page.locator("#item-list .item-title").inner_text() == "Atlas 项目进展"
                assert page.locator("#item-list").get_by_text("projects", exact=True).is_visible()
                assert "insight-one" not in page.locator("#item-list").inner_text()
                page.locator("#item-list .list-item").click()
                page.locator("#detail").get_by_role(
                    "heading", name="Atlas 项目进展", exact=True
                ).wait_for()
                page.locator("#detail").get_by_text("No stored connections.", exact=True).wait_for()
                page.locator("#detail").get_by_text(
                    "Alice is building Atlas.", exact=True
                ).wait_for()
                assert page.locator("#detail").get_by_text("insight-one", exact=True).is_visible()
                for locator in ({}, {"retrieval_text": None}, {"retrieval_text": "   "}):
                    insight.pop("title", None)
                    insight["locator"] = locator
                    page.locator("#refresh-list").click()
                    page.locator("#item-list .item-title").get_by_text(
                        "Alice is building Atlas.", exact=True
                    ).wait_for()
                    page.locator("#item-list .list-item").click()
                    page.locator("#detail").get_by_role(
                        "heading", name="insight-one", exact=True
                    ).wait_for()
                insight["title"] = "Atlas 项目进展"
                insight["locator"] = {
                    "title": "Atlas 项目进展",
                    "retrieval_text": "Atlas project latest progress",
                }
                page.locator("#refresh-list").click()
                page.locator("#item-list .item-title").get_by_text(
                    "Atlas 项目进展", exact=True
                ).wait_for()
                page.locator("#item-list .list-item").click()
                page.locator("#detail").get_by_role(
                    "heading", name="Atlas 项目进展", exact=True
                ).wait_for()
                page.get_by_role("button", name="Open supporting memory one", exact=True).click()
                entities = page.get_by_role("region", name="Entities in this memory", exact=True)
                entities.get_by_role("button", name="Atlas", exact=True).wait_for()
                page.locator("#language").select_option("zh-CN")
                assert page.locator("html").get_attribute("lang") == "zh-CN"
                assert page.get_by_role("button", name="记忆", exact=True).is_visible()
                assert page.get_by_role("button", name="洞察", exact=True).is_visible()
                assert page.get_by_role("button", name="检索", exact=True).is_visible()
                assert page.get_by_role("button", name="共同实体", exact=True).is_visible()
                assert page.get_by_role("heading", name="来源消息", exact=True).is_visible()
                assert page.locator("#detail .source-text").inner_text() == fact["text"]
                assert page.get_by_role("button", name="Atlas", exact=True).is_visible()
                page.locator("#language").select_option("en")
                assert entities.get_by_text("Mentioned together", exact=False).is_visible()
                connections = page.get_by_role("region", name="Memory connections", exact=True)
                graph = connections.get_by_role("region", name="Connection map", exact=True)
                graph.get_by_role("button", name="Open connected memory two", exact=True).wait_for()
                assert graph.get_by_text("This memory", exact=True).is_visible()
                assert graph.locator('path[data-kind="caused_by"][marker-end]').count() == 1
                assert graph.locator('path[data-kind="updates"][marker-end]').count() == 1
                assert graph.locator('path[data-kind="temporal"][marker-end]').count() == 0
                assert (
                    graph.get_by_role("button", name="Open connected memory", exact=False).count()
                    == 6
                )
                boxes = graph.locator(".map-node").evaluate_all(
                    "nodes => nodes.map(node => { const r = node.getBoundingClientRect(); "
                    "return {x:r.x,y:r.y,right:r.right,bottom:r.bottom}; })"
                )
                for index, box in enumerate(boxes):
                    for other in boxes[index + 1 :]:
                        assert not (
                            box["x"] < other["right"]
                            and box["right"] > other["x"]
                            and box["y"] < other["bottom"]
                            and box["bottom"] > other["y"]
                        )
                graph.get_by_role("button", name="Next", exact=True).click()
                assert (
                    graph.get_by_role("button", name="Open connected memory", exact=False).count()
                    == 2
                )
                graph.get_by_role("button", name="Previous", exact=True).click()
                graph.get_by_role("button", name="Open connected memory two", exact=True).click()
                graph.get_by_role("button", name="Open connected memory one", exact=True).wait_for()
                page.locator("#item-list .list-item").first.click()
                entities.get_by_role("button", name="Atlas", exact=True).wait_for()
                connections.get_by_role("button", name="List", exact=True).click()
                assert connections.get_by_text("Caused by", exact=True).is_visible()
                assert connections.get_by_text("Updated by", exact=True).is_visible()
                assert connections.get_by_text("Event time · 1 day apart", exact=True).is_visible()
                page.locator("#language").select_option("zh-CN")
                assert (
                    page.get_by_role("region", name="记忆关系", exact=True)
                    .get_by_text("后续更新", exact=True)
                    .is_visible()
                )
                page.locator("#language").select_option("en")
                entities.get_by_role("button", name="Atlas", exact=True).click()
                assert connections.locator(".connection-item").count() == 1
                assert connections.get_by_text("Shared entity · Atlas", exact=True).is_visible()
                connections.get_by_role("button", name="All", exact=True).click()
                connections.get_by_role("button", name="Causal", exact=True).click()
                assert connections.locator(".connection-item").count() == 1
                connections.get_by_role("button", name="Open memory two", exact=True).click()
                graph.get_by_role("button", name="Open connected memory one", exact=True).wait_for()
                assert connections.get_by_role("button", name="Causal", exact=True).count() == 0
                connections.get_by_role("button", name="Updates & similar", exact=True).click()
                assert graph.get_by_role("button", name="Open connected memory one").is_visible()
                page.locator("#item-list .list-item").first.click()
                entities.get_by_role("button", name="Atlas", exact=True).wait_for()
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator("#language").select_option("zh-CN")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.emulate_media(color_scheme="dark")
                assert page.get_by_role("button", name="共同实体", exact=True).is_visible()
                page.locator("#language").select_option("en")
                assert entities.is_visible()
                assert not errors
                page.get_by_role("button", name="Retrieve", exact=True).click()
                page.locator("#query").fill("What connects Alice to Atlas?")
                page.get_by_label("Retrieval mode", exact=True).select_option(recall_level)
                page.locator("#search-form button").click()
                page.locator("#detail").get_by_text(
                    "Alice joined Atlas [1].", exact=True
                ).wait_for()
                assert retrievals == [
                    {
                        "user_id": "alice",
                        "query": "What connects Alice to Atlas?",
                        "recall_level": recall_level,
                        "allow_partial": True,
                    }
                ]
                search_status = page.locator("#detail .detail-row").filter(has_text="Search status")
                assert search_status.get_by_text("Completed", exact=True).is_visible()
                assert "Partial" not in page.locator("#detail").inner_text()
                assert "Some indexing" not in page.locator("#detail").inner_text()
                page.get_by_role("button", name="Trace", exact=True).click()
                stats = page.locator("#detail .trace-stats")
                stats.get_by_text("Completed", exact=True).wait_for()
                assert "Partial" not in stats.inner_text()
                page.get_by_role("button", name="Context", exact=True).click()
                retrieved_items = page.locator("#item-list").inner_text()
                retrieved_summary = page.locator("#list-summary").inner_text()
                assert re.fullmatch(r"2 shown · \d+\.\d{2}s", retrieved_summary)
                pause_trace = True
                with page.expect_request("**/debug/traces/trace-one"):
                    page.get_by_role("button", name="Trace", exact=True).click()
                page.locator("#item-list .list-item").first.click()
                entities.get_by_role("button", name="Atlas", exact=True).wait_for()
                with page.expect_response("**/debug/traces/trace-one") as traced:
                    pending_traces[0].fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"status": "complete", "decisions": {}}),
                    )
                traced.value.finished()
                page.evaluate("() => new Promise(requestAnimationFrame)")
                assert entities.get_by_role("button", name="Atlas", exact=True).is_visible()
                assert (
                    page.locator('[data-view="retrieve"]').get_attribute("aria-pressed") == "true"
                )
                assert page.locator("#list-title").inner_text() == "Retrieved evidence"
                assert page.locator("#query").input_value() == "What connects Alice to Atlas?"
                assert page.locator("#recall-level").input_value() == recall_level
                assert page.locator("#list-summary").inner_text() == retrieved_summary
                assert page.locator("#item-list").inner_text() == retrieved_items
                assert (
                    page.locator('#item-list [aria-current="true"]').get_attribute("data-unit-id")
                    == "unit-one"
                )
                page.locator("#source-messages").get_by_text(
                    "I joined Atlas after funding.", exact=True
                ).wait_for()
                page.locator("#item-list .list-item").nth(1).click()
                page.locator("#detail").get_by_role(
                    "heading", name="Atlas 项目进展", exact=True
                ).wait_for()
                assert page.locator("#detail .source-text").inner_text() == insight["text"]
                assert (
                    page.locator('[data-view="retrieve"]').get_attribute("aria-pressed") == "true"
                )
                assert page.locator("#item-list").inner_text() == retrieved_items
                assert (
                    page.locator('#item-list [aria-current="true"]').get_attribute("data-unit-id")
                    == "unit-insight"
                )
                page.locator("#source-messages").get_by_text(
                    "I joined Atlas after funding.", exact=True
                ).wait_for()
                page.get_by_role("button", name="Retrieve", exact=True).click()
                page.locator("#detail").get_by_text(
                    "Alice joined Atlas [1].", exact=True
                ).wait_for()
                assert page.locator("#item-list").inner_text() == retrieved_items
                fail_retrieval = True
                page.locator("#query").fill("openclaw")
                page.locator("#search-form button").click()
                playwright.expect(page.locator("#status")).to_have_text(
                    "Retrieval is currently unavailable (RecallUnavailable)."
                )
                assert page.locator("#item-list").inner_text() == retrieved_items
                assert page.locator("#list-summary").inner_text() == retrieved_summary
                assert (
                    page.locator("#detail")
                    .get_by_text("Alice joined Atlas [1].", exact=True)
                    .is_visible()
                )
                page.locator("#language").select_option("zh-CN")
                playwright.expect(page.locator("#status")).to_have_text(
                    "检索服务当前不可用（RecallUnavailable）。"
                )
                page.locator("#language").select_option("en")
                fail_retrieval = False
                diagnostics = {"partial": True, "readiness": "ready", "degraded": ["dense"]}
                pause_trace = False
                page.locator("#search-form button").click()
                playwright.expect(page.locator("#status")).to_have_text("2 cited items returned.")
                assert page.locator("#item-list .list-item").count() == 2
                assert search_status.get_by_text("Degraded (dense)", exact=True).is_visible()
                page.get_by_role("button", name="Trace", exact=True).click()
                stats.get_by_text("Degraded (dense)", exact=True).wait_for()
                assert not errors
                page.set_viewport_size({"width": 1440, "height": 900})
                page.get_by_role("button", name="Memories", exact=True).click()
                page.locator("#item-list .list-item").first.wait_for()
                pause_detail = True
                with page.expect_request("**/memories/one?memory_type=basic"):
                    page.locator("#item-list .list-item").first.click()
                page.get_by_role("button", name="Insights", exact=True).click()
                pending[0].fulfill(
                    status=200, content_type="application/json", body=json.dumps(detail)
                )
                page.locator('[data-collection="insights"][aria-pressed="true"]').wait_for()
                assert entities.count() == 0
                page.get_by_role("button", name="Sign out", exact=True).click()
                assert page.locator("#detail").get_by_text("Alice", exact=False).count() == 0
            finally:
                context.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
