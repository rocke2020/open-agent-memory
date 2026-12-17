from pathlib import Path
from runpy import run_path

import httpx
import pytest

SCRIPT = Path(__file__).parents[2] / "tools/get_user_profile_history.py"


@pytest.mark.parametrize(
    "markdown",
    [
        "## Main content\n\nUses {name} in templates [1].\n\n## References\n\n1. Chat",
        "## Templates\n\n{name} and {role}",
    ],
)
def test_export_follows_filtered_pages_and_preserves_raw_profile_text(tmp_path, markdown):
    raw = '{"name": "林".replace("a","b")}'
    stamp = "2026-12-17T02:35:03.393006+00:00"
    entry = {
        "profile_revision": 2,
        "previous_content": f"## Profile\n\n```json\n{raw}\n```",
        "changed_at": stamp,
        "updated_at": None,
        "instruction": None,
        "references": [],
        "omitted": [],
    }

    def respond(request):
        assert request.url.path == "/v1/users/alice/profiles/work/history"
        if "after" not in request.url.params:
            return httpx.Response(200, json={"items": [], "next_after": 3, "policy_epoch": 0})
        assert request.url.params["after"] == "3"
        items = [entry, {**entry, "profile_revision": 1, "previous_content": markdown}]
        return httpx.Response(200, json={"items": items, "next_after": None, "policy_epoch": 0})

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client:
        saved, skipped = run_path(str(SCRIPT))["export_history"](client, "alice", "work", tmp_path)
    assert (saved, skipped) == (2, 0)
    assert (tmp_path / "2026-12-17-02-35-03-393006-r2.json").read_text() == raw
    assert (tmp_path / "2026-12-17-02-35-03-393006-r1.md").read_text() == markdown


def test_export_rejects_invalid_history_instead_of_reporting_an_empty_result(tmp_path):
    def respond(request):
        assert request.url.path == "/v1/users/alice/profile/history"
        return httpx.Response(200, json={"error": "unavailable"})

    export_history = run_path(str(SCRIPT))["export_history"]
    with (
        httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client,
        pytest.raises(ValueError),
    ):
        export_history(client, "alice", "user", tmp_path)
    assert not list(tmp_path.iterdir())
