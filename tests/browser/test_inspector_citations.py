"""Verify that memory details expose the evidence behind the selected record."""

import pytest
from test_inspector_collection import collection as collection
from test_inspector_languages import inspector_browser as inspector_browser


@pytest.mark.parametrize("width", [390, 1440])
def test_memory_details_show_the_cited_passage_and_mark_the_supporting_quote(collection, width):
    page = collection
    page.set_viewport_size({"width": width, "height": 900})
    citation = {"source_id": "meeting", "source_version": 2, "passage_id": "p2"}
    passage_text = "📌 The red notebook is on the top shelf. The call ended with ha ha ha."
    page.route(
        "**/memories/m1?memory_type=basic",
        lambda route: route.fulfill(
            json={
                "unit_id": "u1",
                "memory_id": "m1",
                "kind": "fact",
                "text": "The notebook is stored on the top shelf.",
                "citations": [
                    {**citation, "span": {"quote": "red notebook"}},
                    {**citation, "span": {"quote": "red notebook is on"}},
                    {**citation, "span": {"quote": "on the top"}},
                    {**citation, "span": {"quote": "top shelf"}},
                    {**citation, "span": {"quote": "ha ha"}},
                    {**citation, "source_version": 1, "span": {"quote": "old source content"}},
                    {
                        **citation,
                        "passage_id": "p201",
                        "span": {"quote": "Backup is in the drawer"},
                    },
                ],
            }
        ),
    )
    page.route(
        "**/evidence/meeting",
        lambda route: route.fulfill(
            json={
                "source_id": "meeting",
                "active_version": 2,
                "passages": [
                    {"passage_id": "p1", "text": "An unrelated chunk.", "locator": {}},
                    {
                        "passage_id": "p2",
                        "text": passage_text,
                        "locator": {"role": "user"},
                    },
                ],
                "passages_truncated": True,
                "original": {"messages": [{"role": "user", "content": "Full meeting transcript."}]},
            }
        ),
    )
    page.get_by_role("button", name="A red notebook", exact=True).click()
    evidence = page.get_by_role("region", name="Cited evidence", exact=True)
    evidence.get_by_text(passage_text, exact=True).wait_for()
    assert evidence.locator("mark").all_text_contents() == ["red notebook is on the top shelf"]
    assert evidence.get_by_text("Backup is in the drawer", exact=True).is_visible()
    assert not evidence.get_by_text("An unrelated chunk.", exact=True).count()
    assert not evidence.get_by_text("old source content", exact=True).count()
    source_messages = page.get_by_role("region", name="Source messages", exact=True)
    source_messages.get_by_text("Full meeting transcript.", exact=True).wait_for()
    page.get_by_role("button", name="Close details", exact=True).click()
    page.get_by_role("button", name="A blue folder", exact=True).click()
    page.locator("#detail").get_by_text("A blue folder", exact=True).wait_for()
    assert evidence.is_hidden()


@pytest.mark.parametrize(
    "case", ["pdf", "text", "image", "superseded", "withdrawn", "invalid-page", "action"]
)
def test_memory_opens_only_current_document_quote_and_verified_chat_spans(collection, case):
    from test_inspector_retrieved_resources import PNG

    page = collection
    page.set_viewport_size({"width": 390 if case == "pdf" else 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    subject = "This is my father's report."
    reply = "Your father qualified in 2024."
    unsupported = "He will definitely be promoted."
    finding = "Qualified on 12 June 2024."
    original = {
        "source_id": "report",
        "source_version": 3,
        "passage_id": "report-p3",
        "parse_revision": 2,
        "quote": finding,
        **({} if case == "text" else {"page": 3}),
    }
    if case == "image":
        original.update(asset="slide:3:image:1", slide=3)
    citations = [
        {
            "support_kind": kind,
            "source_id": "turn",
            "source_version": 1,
            "passage_id": role,
            "span": {"role": role, "support_only": True, "message_id": role, "quote": quote},
        }
        for role, quote, kind in [("user", subject, "subject"), ("assistant", reply, "source")]
    ]
    if case == "action":
        citations[0]["support_kind"] = "request"
    else:
        citations.append({**original, "span": original, "support_kind": "resource"})
    fact = {
        "kind": "fact",
        "memory_id": "m1",
        "unit_id": "u1",
        "text": "The user's father qualified in 2024.",
        "citations": citations,
    }
    page.route("**/memories/m1?memory_type=basic", lambda route: route.fulfill(json=fact))
    page.route(
        "**/evidence/turn",
        lambda route: route.fulfill(
            json={
                "source_id": "turn",
                "active_version": 1,
                "passages": [
                    {"passage_id": "user", "text": subject},
                    {"passage_id": "assistant", "text": reply},
                ],
                "original": {
                    "messages": [
                        {"role": "user", "content": subject},
                        {"role": "assistant", "content": f"{reply} {unsupported}"},
                    ]
                },
            }
        ),
    )
    requested = []
    page.on("request", lambda request: requested.append(request.url))
    page.route(
        "**/resources/report*",
        lambda route: route.fulfill(
            json={
                "resource_id": "report",
                "active_version": 4 if case == "superseded" else 3,
                "title": "Qualification record",
                "media_type": {"text": "text/plain", "image": "application/vnd.ms-powerpoint"}.get(
                    case, "application/pdf"
                ),
                "page_count": 2 if case == "invalid-page" else 5,
            }
        ),
    )
    page.route(
        "**/resources/report/original*",
        lambda route: route.fulfill(content_type="image/png", body=PNG),
    )
    page.route(
        "**/resources/report/pages/3/image?version=3",
        lambda route: route.fulfill(content_type="image/png", body=PNG),
    )
    page.get_by_role("button", name="A red notebook", exact=True).click()
    evidence = page.get_by_role("region", name="Cited evidence", exact=True)
    evidence.get_by_text(subject, exact=True).wait_for()
    assert not any("/evidence/report" in url for url in requested)
    assert evidence.get_by_text(reply, exact=True).is_visible()
    assert unsupported not in page.locator("body").inner_text()
    if case == "action":
        assert not any("/evidence/turn" in url for url in requested)
        return
    assert evidence.get_by_text(finding, exact=True).is_visible()
    if case == "withdrawn":
        page.route("**/memories/m1?memory_type=basic", lambda r: r.fulfill(status=404, json={}))
    evidence.get_by_role("button", name="Inspect source", exact=True).click()
    detail = page.locator("#detail")
    if case in ("superseded", "withdrawn", "invalid-page"):
        detail.get_by_text("This item is no longer available under current policy.").wait_for()
        assert finding not in detail.inner_text()
        assert not any("/pages/" in url for url in requested)
    else:
        detail.get_by_text("Qualification record", exact=True).wait_for()
        detail.get_by_text(finding, exact=True).wait_for()
        if case == "pdf":
            detail.get_by_role("img", name="Original PDF page 3").wait_for()
            assert any(url.endswith("/report/pages/3/image?version=3") for url in requested)
            detail.get_by_role("button", name="Back to results").click()
        else:
            detail.get_by_role("button", name="Open memory →").click()
        evidence.get_by_text(finding, exact=True).wait_for()
        detail.get_by_role("button", name="Inspect source", exact=True).last.click()
        detail.get_by_text("Source Evidence", exact=True).wait_for()
        assert unsupported in detail.inner_text()
    assert not errors


def test_insight_opens_each_distinct_quote_from_the_same_document_passage(collection):
    page = collection
    citations = [
        {
            "support_kind": "resource",
            "source_id": "handbook",
            "source_version": 4,
            "passage_id": "chapter-2",
            "parse_revision": 1,
            "quote": quote,
        }
        for quote in ("First inspection in June.", "Second inspection in July.")
    ]
    page.route(
        "**/memories/i1?memory_type=insight",
        lambda route: route.fulfill(
            json={
                "kind": "insight",
                "insight_id": "i1",
                "unit_id": "u3",
                "text": "The document lists two inspections.",
                "citations": citations,
            }
        ),
    )
    page.route(
        "**/resources/handbook*",
        lambda route: route.fulfill(
            json={
                "resource_id": "handbook",
                "active_version": 4,
                "title": "Inspection schedule",
                "media_type": "text/plain",
            }
        ),
    )
    page.get_by_role("button", name="Insights", exact=True).click()
    page.locator("#item-list .list-item").first.click()
    evidence = page.get_by_role("region", name="Cited evidence", exact=True)
    evidence.get_by_text("Second inspection in July.", exact=True).wait_for()
    controls = evidence.get_by_role("button", name="Inspect source")
    assert controls.count() == 2
    controls.last.click()
    page.locator("#detail").get_by_text("Inspection schedule").wait_for()
    assert page.locator("#detail .source-text").all_text_contents() == [
        "Second inspection in July."
    ]
