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
