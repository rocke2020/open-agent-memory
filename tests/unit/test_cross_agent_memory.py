"""Exercise the installed commands with real Git worktrees and an isolated OAM peer."""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

HERE = Path(__file__).resolve().parents[2] / "skills" / "oam-cross-memory"
THREAD = "bf11c450-ccff-47e2-9218-3988f0475346"
QUESTION = "Which queue did we reject?\nInclude the measurement and the next step."


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


class Peer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, data, status=200):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):
        peer: Any = self.server
        url = urlsplit(self.path)
        if url.path == "/v1/capabilities":
            peer.public_auth.append(self.headers.get("Authorization"))
            return self.respond(
                {
                    "config_sha256": peer.config,
                    "auth_mode": peer.mode,
                    "index_generation_id": peer.generation,
                    **peer.route,
                    "limits": {"retry": {"max_attempts": peer.attempts}},
                    "features": {"resource_update_order": True} if peer.ordered else {},
                }
            )
        peer.private_auth.append(self.headers.get("Authorization"))
        auth = self.headers.get("Authorization")
        if url.path == "/v1/users":
            if auth == "Bearer admin-test":
                return self.respond({"items": []})
            return self.respond(
                {"detail": {"code": "AdministrationDenied", "retryable": False}}, 403
            )
        user = url.path.split("/")[3]
        if (
            peer.mode == "shared_key"
            and auth
            in (
                "Bearer codex-test",
                "Bearer claude-test",
            )
            and not user.endswith("-from-" + auth.split()[1].split("-")[0])
        ):
            return self.respond({"detail": {"code": "UserUnavailable"}}, 404)

        peer.reads.append(user)
        if url.path.endswith("/resources"):
            query = parse_qs(url.query)
            if "label" not in query:
                rows = [
                    dict(
                        row,
                        operation_status=peer.status,
                        source_searchable=peer.searchable,
                    )
                    for (owner, _), row in peer.rows.items()
                    if owner == user
                ]
                start = int(query.get("after", ["0"])[0])
                end = start + 3
                return self.respond(
                    {
                        "items": rows[start:end],
                        "next_after": str(end) if end < len(rows) else None,
                    }
                )
            label = query["label"][0]
            row = peer.rows.get((user, label))
            if not row:
                if peer.mode == "shared_key" or user in peer.users:
                    return self.respond({"items": [], "next_after": None})
                return self.respond({"detail": {"code": "UserUnavailable"}}, 404)
            return self.respond({"items": [row], "next_after": None})
        op = url.path.split("/")[-1]
        if "/resources/" in url.path:
            row = next(
                row
                for (owner, _), row in peer.rows.items()
                if owner == user and row["resource_id"] == op
            )
            return self.respond(
                {
                    **row,
                    "metadata": {"source_updated_at": peer.times[op]},
                    "operation_status": peer.status,
                    "source_searchable": peer.searchable,
                    **peer.override,
                }
            )
        return self.respond(
            {
                **peer.ops[op],
                "status": peer.status,
                "readiness": {"accepted": True, "source_searchable": peer.searchable},
                **peer.override,
            }
        )

    def do_POST(self):
        peer: Any = self.server
        peer.private_auth.append(self.headers.get("Authorization"))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/recall":
            peer.queries.append(body)
            if peer.on_recall:
                peer.on_recall()
            return self.respond(
                {
                    "items": peer.items,
                    "context": "UNFILTERED",
                    "trace_id": "tr_123",
                    "diagnostics": {
                        "generative_calls": 0,
                        **peer.diagnostics,
                    },
                },
                peer.http,
            )
        user = self.path.split("/")[3]
        key = self.headers["Idempotency-Key"]
        peer.sends.append((self.command, self.path, key, self.headers.get("If-Match"), body))
        if peer.rejection:
            return self.respond({"detail": "rejected"}, peer.rejection)
        if peer.drop == "before":
            peer.drop = None
            return
        if key not in peer.keys:
            if self.command == "PUT":
                rid = self.path.split("/")[-1]
                label = next(
                    lb
                    for (owner, lb), row in peer.rows.items()
                    if owner == user and row["resource_id"] == rid
                )
            else:
                label = body["labels"][0]
            prev = peer.rows.get((user, label), {})
            version = prev.get("active_version", 0) + 1
            peer.users.add(user)
            rid = prev.get("resource_id", f"res_{len(peer.rows) + len(peer.deleted)}")
            peer.times[rid] = body.get("source_updated_at")
            op = f"op_{len(peer.ops)}"
            peer.rows[user, label] = {
                "resource_id": rid,
                "title": body["title"],
                "labels": body.get("labels", prev.get("labels", [])),
                "operation_id": op,
                "active_version": version,
                "sha256": hashlib.sha256(body["text"].encode()).hexdigest(),
            }
            peer.ops[op] = peer.keys[key] = {
                "source_id": rid,
                "operation_id": op,
                "revision": version,
                "readiness": {"accepted": True},
            }
        if peer.drop == "after":
            peer.drop = None
            return
        self.respond({**peer.keys[key], **peer.receipt}, 202)

    def do_DELETE(self):
        peer: Any = self.server
        _, version, users, user, resources, rid = self.path.split("/")
        assert (version, users, resources) == ("v1", "users", "resources")
        peer.private_auth.append(self.headers.get("Authorization"))
        key = next(
            (k for k, r in peer.rows.items() if k[0] == user and r["resource_id"] == rid), None
        )
        if not key:
            return self.respond({"detail": {"code": "SourceNotFound"}}, 404)
        row = peer.rows[key]
        result = {
            "source_id": rid,
            "status": "excluded",
            "excluded_versions": list(range(1, row["active_version"] + 1)),
            "cleanup_operation_id": f"cleanup_{rid}",
            "cleanup_status": "accepted",
        }
        if peer.override:
            return self.respond({**result, **peer.override}, 202)
        peer.deleted.append((user, rid))
        del peer.rows[key]
        if peer.drop == "after":
            peer.drop = None
            return
        self.respond(result, 202)

    def do_PUT(self):
        if not self.path.endswith("/labels"):
            return self.do_POST()
        peer: Any = self.server
        labels = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["labels"]
        user, rid = self.path.split("/")[3:6:2]
        row = next(
            r for (owner, _), r in peer.rows.items() if owner == user and r["resource_id"] == rid
        )
        peer.label_updates.append((rid, labels))
        row["labels"] = labels
        self.respond({"labels": labels, **peer.override})


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = tmp_path / "repo"
    project.mkdir()
    home.mkdir()
    monkeypatch.chdir(project)
    for k in os.environ.copy():
        if k.startswith(("GIT_", "OAM_", "CLAUDE_", "CODEX_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(home))
    git("init", "-q")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "init",
    )
    peer: Any = ThreadingHTTPServer(("127.0.0.1", 0), Peer)
    peer.rejection = None
    peer.mode = "none"
    peer.attempts = 4
    peer.ordered = True
    peer.public_auth, peer.private_auth = [], []
    peer.config = "a" * 64
    peer.generation = "gen_test"
    peer.route = {"text_retrieval_route_sha256": "d" * 64}
    peer.rows, peer.ops, peer.keys, peer.override, peer.receipt = {}, {}, {}, {}, {}
    peer.times = {}
    peer.users, peer.deleted = set(), []
    peer.label_updates = []
    peer.items, peer.queries, peer.sends, peer.reads, peer.diagnostics = [], [], [], [], {}
    peer.status, peer.searchable, peer.on_recall, peer.drop, peer.http = (
        "succeeded",
        True,
        None,
        None,
        200,
    )
    peer.project, peer.home = project, home
    peer.state = home / ".local/share/oam-cross-memory"
    peer.claude = (
        home / ".claude/projects" / re.sub("[^a-zA-Z0-9]", "-", str(project.resolve())) / "memory"
    )
    peer.v1, peer.v2 = [
        home / ".codex" / name / "rollout_summaries" for name in ("memories", "memories_v2")
    ]
    for root in (peer.claude, peer.v1, peer.v2):
        root.mkdir(parents=True)
    peer.topic = peer.claude / "experiment.md"
    peer.topic.write_bytes(b"Rejected bronze.\r\nUse purple.\r\n")
    peer.summary = f"thread_id: {THREAD}\ncwd: {project.resolve()}\n\n# Rejected ocean after 53 ms."
    (peer.v1 / "summary.md").write_text(peer.summary)

    def execute(*args, ok=True, cwd=project, stdin=None):
        result = subprocess.run(
            args, capture_output=True, text=True, cwd=cwd, timeout=20, input=stdin
        )
        assert (result.returncode == 0) == ok, (
            result.returncode,
            result.stdout,
            result.stderr,
        )
        return (result.stdout + result.stderr).strip()

    def owner(*args, **kwargs):
        return execute(sys.executable, "-I", HERE / "configure.py", *args, **kwargs)

    def select(*args, **kwargs):
        command = ("select", "--port", str(peer.server_port), *args)
        preview = owner(*command, **kwargs)
        if kwargs.get("ok", True):
            token = re.findall(r"--approve ([a-f0-9]+)", preview)[0]
            owner(*command, "--approve", token)
        return preview

    def run(host="codex", *args, **kwargs):
        return execute(
            home / f".{host}/skills/oam-cross-memory/run",
            *(args or ("lookup", QUESTION)),
            **kwargs,
        )

    peer.run, peer.select, peer.owner = run, select, owner
    worker = threading.Thread(target=peer.serve_forever, args=(0.02,))
    worker.start()
    try:
        owner("install")
        yield peer
    finally:
        peer.shutdown()
        peer.server_close()
        worker.join()


def item(text="Rejected bronze.", revision=1, source="res_0"):
    return {
        "kind": "resource_passage",
        "unit_id": "passage_1",
        "text": text,
        "citations": [{"source_id": source, "source_version": revision, "block": "text:0"}],
    }


def first_handle(output):
    match = re.search(r"open ([a-f0-9]{24})", output)
    assert match
    return match[1]


def test_skill_advertises_selective_handoffs_and_its_boundaries():
    # Automatic selection depends on the discovery metadata, before the body is read.
    _, header, _ = (HERE / "SKILL.md").read_text().split("---", 2)
    metadata = yaml.safe_load(header)
    assert metadata["name"] == HERE.name
    assert not metadata.get("disable-model-invocation", False)
    description = metadata["description"].lower()
    for cue in ("explicit", "unresolved", "native memory", "routine", "follow-ups"):
        assert cue in description
    assert "self-contained" in description and "approved" in description
    assert "secrets" in description and "credentials" in description


@pytest.mark.parametrize(
    ("caller", "author", "detail"),
    [("codex", "claude", "Rejected bronze."), ("claude", "codex", "Rejected ocean after 53 ms.")],
)
def test_ordinary_coding_question_uses_one_opposite_author_relevance_query(
    pilot, caller, author, detail
):
    p = pilot
    p.select("--global")
    question = "Recommend a queue for our importer.\nExplain the performance tradeoff."
    p.items = [item(detail)]
    output = p.run(caller, "lookup", stdin=question + "\n")
    user = json.loads((p.state / "selection.json").read_bytes())["users"][author]
    assert set(p.reads) == {user}
    assert p.queries == [{"user_id": user, "query": question, "include": {"chunks": True}}]
    assert detail in output and f"[{author} ·" in output


def test_both_launchers_keep_their_own_store_and_collection_out(pilot):
    p = pilot
    preview = p.select("--claude", "experiment.md", "--codex", "memories/summary.md")
    assert "Rejected bronze" in preview and "Rejected ocean" in preview
    assert not p.queries and not p.sends
    p.items = [
        item(),
        item("unrelated", source="spoof"),
        dict(item("learned"), kind="fact"),
    ]
    out = p.run()
    assert "Rejected bronze" in out and "experiment.md" in out and "claude" in out.lower()
    assert all(s not in out for s in ("UNFILTERED", "unrelated", "learned", "ocean"))
    method, url, _, match, body = p.sends[0]
    assert len(p.sends) == 1 and method == "POST" and match is None and "user_id" not in body
    assert body["text"].encode() == p.topic.read_bytes()
    assert (body["input_type"], body["indexing_mode"], body["update_mode"]) == (
        "document",
        "light",
        "replace",
    )
    author = url.split("/")[3]
    assert author.endswith("-from-claude") and set(p.reads) == {author}
    assert p.queries == [
        {
            "user_id": author,
            "query": QUESTION,
            "include": {"chunks": True},
        }
    ]
    p.items = [item("Rejected ocean after 53 ms.", source="res_1"), item()]
    out = p.run("claude")
    assert "53 ms" in out and "bronze" not in out
    assert len(p.sends) == 2 and p.sends[-1][-1]["text"] == p.summary
    assert p.queries[-1]["user_id"].endswith("-from-codex")
    assert p.state.stat().st_mode & 0o077 == 0
    for f in p.state.rglob("*.json*"):
        assert f.stat().st_mode & 0o077 == 0
        assert "Rejected bronze" not in f.read_text() and "Which queue" not in f.read_text()


@pytest.mark.parametrize("caller", ["codex", "claude"])
def test_lookup_removes_only_the_deleted_authors_last_note_and_allows_restore(pilot, caller):
    p = pilot
    p.select("--global")
    p.run(caller)
    user = p.queries[-1]["user_id"]
    path = p.topic if caller == "codex" else p.v1 / "summary.md"
    original = path.read_bytes()
    path.write_bytes(original + b" version two")
    p.run(caller)
    other = "claude" if caller == "codex" else "codex"
    p.run(other)
    path.unlink()
    assert "No shared note" in p.run(caller)
    assert p.deleted == [(user, "res_0")]
    assert [r["resource_id"] for r in p.rows.values()] == ["res_1"]
    assert "No shared note" in p.run(caller)
    assert len(p.queries) == 3 and len(p.deleted) == 1
    path.write_bytes(original)
    p.run(caller)
    path.write_bytes(original + b" version two")
    p.run(caller)
    assert len(p.keys) == 5
    assert sorted(r["active_version"] for r in p.rows.values()) == [1, 2]


def test_pre_upgrade_claude_note_is_removed_by_path_and_receipt_while_index_updates(pilot):
    p = pilot
    index = p.claude / "MEMORY.md"
    index.write_text("[bronze](experiment.md)\nKeep this.")
    other = p.claude.parents[1] / "elsewhere/memory/experiment.md"
    other.parent.mkdir(parents=True)
    other.write_text("Other project.")
    p.select("--global")
    p.run()
    user = p.queries[0]["user_id"]
    for path in p.state.glob("note-*.json"):
        path.write_text(json.dumps({"accepted": json.loads(path.read_bytes())["accepted"]}))
    # A separate Resource with a plausible filename and label is outside the skill.
    label = "xmem-" + "c" * 64
    p.rows[user, label] = dict(next(iter(p.rows.values())), resource_id="foreign", labels=[label])
    p.topic.unlink()
    index.write_text("Keep this.")
    assert "Keep this" in p.run("codex", "direct", index.name)
    assert not p.deleted
    p.run()
    assert p.deleted == [(user, "res_1")]
    assert {r["resource_id"]: r["active_version"] for r in p.rows.values()} == {
        "res_0": 2,
        "res_2": 1,
        "foreign": 1,
    }
    assert p.sends[-1][-1]["text"] == "Keep this."
    assert other.read_text() == "Other project."


@pytest.mark.parametrize("grant", ["named", "future"])
def test_removed_file_requires_an_active_grant_and_matching_remote_revision(pilot, grant):
    p = pilot
    args = ("--claude", p.topic.name) if grant == "named" else ("--future", "claude")
    p.select(*args)
    p.run()
    p.select("--claude", p.topic.name)  # A live file in a narrower grant.
    p.topic.write_bytes(b"\xff")
    p.run()
    p.topic.unlink()
    p.topic.symlink_to(p.home / "missing")
    p.run(ok=False)
    p.topic.unlink()
    p.owner("disable")
    p.run(ok=False)
    (p.claude / "keep.md").write_text("Still selected.")
    p.select("--claude", "keep.md")
    p.run()
    assert not p.deleted
    p.topic.write_text("Original path restored.")
    p.select(*args)
    p.topic.unlink()
    row = next(iter(p.rows.values()))
    row["active_version"] = 2
    # The directory grant still has a verified note for ordinary recall.
    p.items = [item("Still selected.", source="res_1")]
    out = p.run(ok=grant == "future")
    assert "conflict" in out and ("Still selected." in out) == (grant == "future")
    assert not p.deleted
    row["active_version"] = 1
    p.run()
    assert len(p.deleted) == 1 and p.deleted[0][1] == "res_0"


def test_missing_store_and_conflicting_or_moved_thread_are_not_deletions(pilot):
    p = pilot
    p.select("--global")
    p.run("claude")
    second = p.v2 / "second.md"
    second.write_text(p.summary + " changed")
    assert "conflicting" in p.run("claude", ok=False)
    second.write_text(p.summary)
    (p.v1 / "summary.md").unlink()
    p.run("claude")
    assert len(p.sends) == 1
    retired = p.home / "retired"
    p.v2.rename(retired)
    p.run("claude")
    p.v2.mkdir()
    p.run("claude")
    assert not p.deleted
    p.v2.rmdir()
    retired.rename(p.v2)
    second.unlink()
    p.run("claude")
    assert len(p.deleted) == 1


def test_hidden_duplicate_store_does_not_turn_a_codex_move_into_a_deletion(pilot):
    p = pilot
    second = p.v2 / "second.md"
    second.write_text(p.summary)
    p.select("--global")
    p.run("claude")
    (p.v1 / "summary.md").unlink()
    p.v2.rename(p.home / "offline")
    p.run("claude")
    assert not p.deleted
    (p.home / "offline").rename(p.v2)
    p.run("claude")
    assert len(p.sends) == 1
    second.unlink()
    p.run("claude")
    assert len(p.deleted) == 1


def test_refresh_while_duplicate_store_offline_preserves_its_copy(pilot):
    p = pilot
    (p.v2 / "second.md").write_text(p.summary)
    p.select("--global")
    p.run("claude")
    p.v2.rename(p.home / "offline")
    p.run("claude")
    (p.v1 / "summary.md").unlink()
    p.run("claude")
    assert not p.deleted
    (p.home / "offline").rename(p.v2)
    p.run("claude")
    assert len(p.sends) == 1


def test_newly_available_store_does_not_prevent_confirmed_deletion(pilot):
    p = pilot
    p.v2.rmdir()
    p.select("--global")
    p.run("claude")
    p.v2.mkdir()
    (p.v1 / "summary.md").unlink()
    p.run("claude")
    assert not p.rows


@pytest.mark.parametrize("named", [False, True])
def test_invalid_second_copy_is_not_a_deleted_thread(pilot, named):
    p = pilot
    second = p.v2 / "second.md"
    second.write_text(p.summary)
    if named:
        p.select("--codex", "memories/summary.md", "--codex", "memories_v2/second.md")
    else:
        p.select("--global")
    p.run("claude")
    (p.v1 / "summary.md").unlink()
    second.write_bytes(b"\xff")
    p.run("claude")
    assert not p.deleted
    second.unlink()
    p.run("claude")
    assert not p.rows


@pytest.mark.parametrize("legacy", [False, True])
def test_codex_directory_grant_excludes_previously_named_plain_markdown(pilot, legacy):
    p = pilot
    path = p.v1 / "plain.md"
    path.write_text("Explicitly selected Markdown.")
    p.select("--codex", "memories/plain.md")
    p.run("claude")
    if legacy:
        receipt = next(p.state.glob("note-*.json"))
        receipt.write_text(json.dumps({"accepted": json.loads(receipt.read_bytes())["accepted"]}))
    p.select("--future", "memories")
    path.unlink()
    p.run("claude")
    assert not p.deleted and len(p.rows) == 2


def test_project_recovers_after_an_empty_store_was_temporarily_unavailable(pilot):
    p = pilot
    p.select("--future", "memories", "--future", "memories_v2")
    p.run("claude")
    offline = p.home / "offline"
    p.v2.rename(offline)
    assert "unavailable store" in p.run("claude")
    offline.rename(p.v2)
    (p.v1 / "summary.md").unlink()
    assert "No shared note" in p.run("claude")
    assert not p.rows


@pytest.mark.parametrize(
    "selection", [("--global",), ("--future", "memories", "--future", "memories_v2")]
)
def test_unrelated_codex_conflict_keeps_only_the_conflicted_thread(pilot, selection):
    p = pilot
    other = p.v1 / "z.md"
    other.write_text(p.summary.replace(THREAD, "f0000000-0000-0000-0000-000000000000"))
    p.select(*selection)
    p.run("claude")
    other.unlink()
    (p.v2 / "moved.md").write_text(p.summary)
    (p.v2 / "different.md").write_text(p.summary + " changed")
    (p.v1 / "summary.md").unlink()
    assert "conflicting" in p.run("claude", ok=False)
    assert [r["resource_id"] for r in p.rows.values()] == ["res_0"]


def test_one_removal_conflict_does_not_block_unrelated_changes(pilot):
    p = pilot
    index = p.claude / "MEMORY.md"
    index.write_text("Index")
    other = p.claude / "z.md"
    other.write_text("Another topic")
    p.select("--global")
    p.run()
    p.topic.unlink()
    other.unlink()
    index.write_text("Revised index")
    row = next(r for r in p.rows.values() if r["title"] == p.topic.name)
    row["active_version"] = 2
    output = p.run()
    assert "conflict" in output
    assert [rid for _, rid in p.deleted] == ["res_2"]
    assert p.sends[-1][-1]["text"] == "Revised index"


@pytest.mark.parametrize("lost", ["after_delete", "after_restore"])
def test_restoration_without_local_receipt_cannot_reuse_excluded_writes(pilot, lost):
    p = pilot
    p.select("--global")
    first = p.topic.read_bytes()
    p.run()
    receipt = next(p.state.glob("note-*.json"))
    p.topic.write_text("Second version")
    p.run()
    p.topic.unlink()
    p.run()
    if lost == "after_delete":
        receipt.unlink(missing_ok=True)
    p.topic.write_bytes(first)
    p.run()
    assert [r["resource_id"] for r in p.rows.values()] == ["res_1"]
    if lost == "after_restore":
        receipt.unlink()
        p.run()
    p.topic.write_text("Second version")
    p.run()
    assert next(iter(p.rows.values()))["active_version"] == 2


def test_lost_delete_response_does_not_replay_the_old_create_when_restored(pilot):
    p = pilot
    p.select("--global")
    p.run()
    original = p.topic.read_bytes()
    p.topic.unlink()
    p.override = {"status": "failed"}
    assert "unconfirmed" in p.run(ok=False)
    assert not p.deleted
    p.override = {}
    p.drop = "after"
    assert "unavailable" in p.run(ok=False)
    assert not p.rows
    p.topic.write_bytes(original)
    p.run()
    assert [r["resource_id"] for r in p.rows.values()] == ["res_1"]


def test_removal_after_lost_first_upload_reply_never_resubmits_deleted_text(pilot):
    p = pilot
    p.select("--global")
    p.drop = "after"
    p.run(ok=False)
    assert p.rows
    p.topic.unlink()
    assert "No shared note" in p.run()
    assert not p.rows and len(p.sends) == 1
    assert all("Rejected bronze" not in f.read_text() for f in p.state.glob("note-*.json"))


def test_claude_directory_grant_does_not_delete_deselected_memory_index(pilot):
    p = pilot
    index = p.claude / "MEMORY.md"
    index.write_text("Index")
    p.select("--claude", "MEMORY.md")
    p.run()
    p.select("--future", "claude")
    index.unlink()
    p.run()
    assert not p.deleted and len(p.rows) == 2


def test_install_does_not_enable_sharing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    proc = subprocess.run(
        [sys.executable, "-I", HERE / "configure.py", "install"], capture_output=True
    )
    assert proc.returncode == 0, proc.stderr
    for host in ("codex", "claude"):
        run = tmp_path / f".{host}/skills/oam-cross-memory/run"
        result = subprocess.run([run, "lookup", QUESTION], capture_output=True)
        assert result.returncode and b"disabled" in result.stderr


def test_install_links_both_hosts_to_one_source_without_copying_code(pilot):
    p = pilot
    p.select("--global")
    saved = (p.state / "selection.json").read_bytes()
    p.owner("install")
    assert (p.state / "selection.json").read_bytes() == saved
    for host in ("claude", "codex"):
        link = p.home / f".{host}/skills/oam-cross-memory"
        assert link.is_symlink() and link.resolve() == HERE
        assert (link / "run").samefile(HERE / "run")
    assert not list(p.state.glob("*.py"))
    ambiguous = subprocess.run([HERE / "run", "lookup", QUESTION], capture_output=True)
    assert ambiguous.returncode and not p.sends and not p.queries


def test_install_does_not_overwrite_an_unrelated_skill(pilot):
    p = pilot
    folder = p.home / ".claude/skills/oam-cross-memory"
    folder.rename(p.home / "old-link")
    folder.mkdir()
    (folder / "SKILL.md").write_text("custom")
    p.owner("install", ok=False)
    assert (folder / "SKILL.md").read_text() == "custom"


def test_install_preview_revocation_and_boundaries(pilot):
    p = pilot
    for name in ("CLAUDE.md", "AGENTS.md", "MEMORY.md", "SKILL.md", "blank.md"):
        (p.claude / name).write_text("UNWANTED" if name != "blank.md" else " ")
    (p.claude / "link.md").symlink_to(p.claude / "CLAUDE.md")
    os.mkfifo(p.claude / "pipe.md")
    (p.project / "private.md").write_text("TRANSCRIPT ONLY")
    assert "UNWANTED" not in p.select("--future", "claude")
    p.run()
    assert len(p.sends) == 1
    p.select("--claude", "../private.md", ok=False)
    p.select("--claude", "CLAUDE.md", ok=False)
    clone = p.home / "repo"
    git("clone", "-q", str(p.project), str(clone))
    p.run(cwd=clone, ok=False)
    linked = p.home / "linked"
    git("worktree", "add", "-q", "-b", "linked", str(linked))
    p.run(cwd=linked, ok=False)
    assert len(p.queries) == 1
    p.select("--worktree", str(linked), "--claude", p.topic.name)
    p.run(cwd=linked)
    assert len(p.queries) == 2
    p.owner("disable")
    p.run(ok=False)
    assert len(p.queries) == 2


def test_late_summary_deduplicates_and_conflicts(pilot):
    p = pilot
    (p.v1 / "summary.md").unlink()
    (p.v2 / "wrong.md").write_text(p.summary.replace(str(p.project.resolve()), "/elsewhere"))
    (p.v2 / "ambiguous.md").write_text("no metadata")
    p.select("--future", "memories", "--future", "memories_v2")
    assert "No shared note" in p.run("claude")
    assert not p.sends and not p.queries and not p.reads
    for root in (p.v1, p.v2):
        (root / "new.md").write_text(p.summary)
    p.run("claude")
    assert len(p.sends) == 1
    (p.v2 / "new.md").write_text(p.summary + " conflict")
    assert "conflict" in p.run("claude", ok=False).lower()
    assert len(p.sends) == 1
    out = p.select("--future", "memories", "--future", "memories_v2", ok=False)
    assert "conflict" in out.lower()
    p.select("--codex", "memories_v2/new.md")
    p.run("claude")
    assert p.sends[-1][0] == "PUT" and p.sends[-1][-1]["text"].endswith(" conflict")
    (p.v2 / "new.md").write_text(p.summary.replace(THREAD, "30000000-0000-4000-8000-000000000123"))
    p.run("claude", ok=False)
    assert len(p.sends) == 2


def test_edit_pending_failed_publication_and_open(pilot):
    p = pilot
    p.select("--claude", p.topic.name)
    p.items = [item()]
    first = p.run()
    ref = re.findall(r"open ([a-f0-9]+)", first)[0]
    assert "Use purple" in p.run("codex", "open", ref)
    p.topic.write_text("Now use vermilion.")
    assert "purple" not in p.run("codex", "open", ref, ok=False)
    p.status = "processing"
    assert "pending" in p.run(ok=False)
    assert len(p.sends) == 2
    method, url, _, match, body = p.sends[-1]
    assert (
        method == "PUT"
        and match == "1"
        and url.endswith("/res_0")
        and body["user_id"] == url.split("/")[3]
    )
    p.status = "failed"
    assert "failed" in p.run(ok=False)
    p.status = "succeeded"
    p.searchable = False
    assert "bronze" not in p.run(ok=False)
    p.searchable = True
    p.override = {"revision": 1}
    p.run(ok=False)
    p.override = {}
    p.items += [item("Now use vermilion.", 2)]
    out = p.run()
    assert "vermilion" in out and "bronze" not in out and len(p.sends) == 2
    ref = re.findall(r"open ([a-f0-9]+)", out)[0]
    p.select("--codex", "memories/summary.md")
    assert "vermilion" not in p.run("codex", "open", ref, ok=False)
    assert "No shared note" in p.run()
    assert len(p.sends) == 2


@pytest.mark.parametrize("when", ["before", "after"])
def test_interrupted_request_replay_or_reconcile(pilot, when):
    p = pilot
    p.select("--claude", p.topic.name)
    p.drop = when
    p.run(ok=False)
    if when == "after":
        p.topic.write_text("new note after interruption")
    p.run()
    if when == "before":
        assert p.sends[0] == p.sends[1] and len(p.ops) == 1
    else:
        assert [s[0] for s in p.sends] == ["POST", "PUT"]
        assert p.sends[1][3] == "1"
    p.topic.write_text("another edit")
    p.drop = "before"
    p.run(ok=False)
    p.select("--codex", "memories/summary.md")
    p.run()
    assert len(p.sends) == 3
    assert all("another edit" not in f.read_text() for f in p.state.glob("*.json"))


def test_concurrent_and_lost_receipt(pilot):
    p = pilot
    p.select("--claude", p.topic.name)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: p.run(), range(2)))
    assert len(p.sends) == 1 and len(p.queries) == 2
    (receipt,) = p.state.glob("note-*.json")
    receipt.unlink()
    p.run()
    assert len(p.sends) == 1
    row = next(iter(p.rows.values()))
    row.update(active_version=9, sha256="b" * 64)
    p.topic.write_text("edit again")
    assert "conflict" in p.run(ok=False)
    assert len(p.sends) == 1


def test_ranked_excerpt_finds_unicode_inside_one_long_line_without_site_packages(pilot):
    p = pilot
    text = "界" * 3000 + "修正后改用三个进程" + "末" * 1800
    p.topic.write_text(text)
    p.select("--claude", p.topic.name)
    p.items = [item(text)]
    result = subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-S",
            p.home / ".codex/skills/oam-cross-memory/handoff.py",
            "lookup",
            "进程数如何修正？",
        ],
        text=True,
    )
    assert "excerpt" in result and "修正后改用三个进程" in result
    assert len(result) < len(text) // 2
    marker = re.search(r"excerpt (\d+):(\d+)/(\d+)", result)
    assert marker
    start, end, total = map(int, marker.groups())
    assert total == len(text) and result.endswith("\n" + text[start:end])
    ref = first_handle(result)
    assert p.run("codex", "open", ref).endswith(text)


def test_excerpts_still_require_current_approved_citations(pilot):
    p = pilot
    p.topic.write_text("测试🐈" * 1000 + " end")
    p.select("--claude", p.topic.name)
    mixed = item("unrelated")
    mixed["citations"] += item(source="wrong")["citations"]
    p.items = [mixed, item(p.topic.read_text()), item("end")]
    out = p.run()
    assert "excerpt" in out and p.topic.read_text() not in out and out.endswith("\nend")
    event = json.loads((p.state / "events.jsonl").read_text().splitlines()[-1])
    assert event["characters"] == len(out) and "tokens" not in event
    ref = first_handle(out)
    assert p.topic.read_text() in p.run("codex", "open", ref)
    assert "unrelated" not in out
    p.items = [item("outside"), dict(item("UNWANTED"), citations=[])]
    p.diagnostics = {"context_budget": {"omitted_ids": ["p1"]}}
    out = p.run()
    assert "omitted" in out and "outside" not in out and "UNWANTED" not in out
    p.items = [item("end")]
    p.on_recall = lambda: p.topic.write_text("changed")
    assert "🐈" not in p.run(ok=False)
    p.route = {"text_retrieval_route_sha256": "b" * 64}
    p.run(ok=False)
    assert len(p.sends) == 1


def test_transport_failure_is_not_a_miss_and_direct_read_is_scoped(pilot):
    p = pilot
    p.select("--claude", p.topic.name)
    p.receipt = {"readiness": {"accepted": False}}
    p.run(ok=False)
    assert not p.queries
    p.receipt = {}
    p.http = 503
    assert "unavailable" in p.run(ok=False)
    assert "bronze" in p.run("codex", "direct", p.topic.name)
    p.run("claude", "direct", p.topic.name, ok=False)
    p.claude.rename(p.home / "missing")
    assert "unavailable" in p.run(ok=False)


@pytest.mark.parametrize("caller,other", [("codex", "claude"), ("claude", "codex")])
def test_empty_opposite_never_opens_own_directory(pilot, caller, other):
    p = pilot
    p.select("--claude", "experiment.md", "--codex", "memories/summary.md")
    p.run(other)
    sent = list(p.sends)
    queries = list(p.queries)
    accessed = list(p.reads)
    opposite = p.topic if other == "claude" else p.v1 / "summary.md"
    opposite.unlink()
    own = p.v1 if caller == "codex" else p.claude
    # Run the installed helper with an audit hook that fails immediately on an own-store open.
    guard = """
import sys,runpy
from pathlib import Path
root=Path(sys.argv[1])
def observe(event,args):
    file_event=event in ('open','os.listdir') and isinstance(args[0],str)
    if file_event and Path(args[0]).is_relative_to(root):
        raise AssertionError("own native store opened")
sys.addaudithook(observe)
sys.argv=sys.argv[2:]
runpy.run_path(sys.argv[0],run_name='__main__')
"""
    answer = subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-c",
            guard,
            own,
            p.home / f".{caller}/skills/oam-cross-memory/handoff.py",
            "lookup",
            QUESTION,
        ],
        text=True,
    )
    assert "No shared note" in answer
    assert p.sends == sent and p.queries == queries and accessed == p.reads
    assert len(sent) == 1 and queries[0]["user_id"].endswith("-from-" + caller)


def test_changed_store_and_ineligible_targets_do_not_upload(pilot):
    p = pilot
    p.select("--claude", p.topic.name)
    p.claude.rename(p.home / "retired")
    p.claude.mkdir()
    p.topic.write_text("replacement store")
    assert "unavailable" in p.run(ok=False)
    assert not p.sends
    p.select("--claude-directory", str(p.v1), "--claude", "summary.md", ok=False)
    p.select("--claude-directory", str(p.home / ".codex"), "--claude", "MEMORY.md", ok=False)
    p.select("--claude-directory", str(p.claude), "--future", "claude", ok=False)


def test_changed_preview_cannot_be_approved_and_untrusted_repo_cannot_reroute(pilot, monkeypatch):
    p = pilot
    args = ("select", "--port", str(p.server_port), "--claude", p.topic.name)
    token = re.findall(r"--approve ([a-f0-9]+)", p.owner(*args))[0]
    p.topic.write_text("a new decision")
    p.owner(*args, "--approve", token, ok=False)
    p.run(ok=False)
    p.select("--claude", p.topic.name)
    monkeypatch.setenv("OAM_USER_ID", "unapproved")
    monkeypatch.setenv("OAM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    (p.project / ".claude").mkdir()
    (p.project / ".claude/settings.json").write_text(json.dumps({"autoMemoryDirectory": str(p.v1)}))
    p.items = [item("a new decision")]
    assert "a new decision" in p.run()
    assert p.queries[0]["user_id"].endswith("-from-claude")


def test_no_unverified_receipt_or_stale_result_on_remote_change(pilot):
    p = pilot
    p.select("--claude", p.topic.name)
    p.items = [item()]

    def supersede():
        next(iter(p.rows.values())).update(active_version=2, sha256="b" * 64)

    p.on_recall = supersede
    out = p.run(ok=False)
    assert "Rejected" not in out and "conflict" in out
    assert len(p.sends) == 1


def test_rank_order_and_multiple_citations(pilot):
    p = pilot
    p.topic.write_text("one two three four")
    p.select("--claude", p.topic.name)
    mixed = item("one two")
    mixed["citations"] += item("two", source="bad")["citations"]
    valid = item("two\n\nthree")
    valid["citations"].append({"block": "text:1", "source_id": "res_0", "source_version": 1})
    p.items = [mixed, valid, item("one"), item("four"), item("three four")]
    out = p.run()
    assert out.count(" · open ") == 4 and "one two" not in out
    assert out.index("two\n\nthree") < out.index("\none") < out.index("\nfour")
    assert "omitted" not in out and out.endswith("\nthree four")


def test_claude_can_open_every_hit_after_a_long_first_result(pilot):
    p = pilot
    parts = [
        "A" * 7191,
        "Initial run",
        "Other findings",
        "Later review",
        "Last result",
        "Correction",
    ]
    (p.v1 / "summary.md").write_text(p.summary + "\n" + "\n".join(parts))
    p.select("--global")
    p.items = [dict(item(text), unit_id=f"passage_{i}") for i, text in enumerate(parts)]
    p.diagnostics = {
        "context_budget": {"source_omitted_ids": ["outside-server-budget"]},
        "partial": True,
    }
    out = p.run("claude", "lookup", QUESTION)
    assert out.startswith("evidence omitted\npartial retrieval")
    entries = out.split("\n\n")[1:]
    assert "excerpt 0:" in entries[0] and "A" in entries[0].split("\n", 1)[1]
    assert len(entries[0]) < len(parts[0]) // 2
    assert [entry.split("\n", 1)[-1] for entry in entries[1:]] == parts[1:]
    handles = re.findall(r" · open ([a-f0-9]{24})", out)
    assert len(set(handles)) == len(parts)
    assert parts[0] in p.run("claude", "open", handles[0])
    assert "Later review" in p.run("claude", "open", handles[3])
    assert len(p.queries) == 1 and p.queries[0]["query"] == QUESTION


def test_ranked_excerpt_surfaces_a_buried_correction_before_an_old_proposal(pilot):
    p = pilot
    correction = "Atlas importer benchmark revised to three workers."
    text = "Warm-up data. " * 430 + correction + " Retry details." * 300
    old = "Old proposal used eight workers."
    p.topic.write_text(text + "\n" + old)
    p.select("--global")
    p.items = [item(text), dict(item(old), unit_id="earlier")]
    out = p.run("codex", "lookup", "What did the Atlas importer benchmark recommend?")
    assert out.index(correction) < out.index(old)
    assert "excerpt" in out and len(out) < len(text) // 3
    handle = first_handle(out)
    assert text in p.run("codex", "open", handle)
    p.topic.write_text("Later revision")
    assert "revoked" in p.run("codex", "open", handle, ok=False)
    assert len(p.queries) == 1


def test_changed_pending_request_never_replays_an_old_body(pilot):
    p = pilot
    p.select("--claude", p.topic.name)
    p.drop = "before"
    p.run(ok=False)
    p.topic.write_text("replaced before acceptance")
    assert "conflict" in p.run(ok=False)
    assert len(p.sends) == 1 and not p.queries
    assert all("Rejected bronze" not in f.read_text() for f in p.state.glob("note-*.json"))


def test_shared_skills_directory_cannot_collapse_host_routes(pilot):
    p = pilot
    skills = p.home / ".claude/skills"
    skills.rename(p.home / "original-skills")
    skills.symlink_to(p.home / ".codex/skills", target_is_directory=True)
    assert "distinct" in p.owner("install", ok=False)


def test_unavailable_collection_cannot_be_recreated_by_a_new_note(pilot):
    p = pilot
    p.select("--future", "claude")
    p.run()
    p.rows.clear()
    p.users.clear()
    (p.claude / "additional.md").write_text("second note")
    assert "unavailable" in p.run(ok=False)
    assert len(p.sends) == 1 and len(p.queries) == 1


@pytest.mark.parametrize("code", [413, 422])
def test_rejected_body_does_not_block_a_corrected_note(pilot, code):
    p = pilot
    p.select("--claude", p.topic.name)
    p.rejection = code
    p.run(ok=False)
    p.rejection = None
    p.topic.write_text("short")
    p.run()
    assert len(p.ops) == 1 and len(p.sends) == 2 and len(p.queries) == 1


def test_quoted_question_preserves_original_text(pilot):
    p = pilot
    p.select("--claude", p.topic.name)
    question = 'What\'s the result?\nInclude `$HOME` and "π".'
    subprocess.run(
        [p.home / ".codex/skills/oam-cross-memory/run", "lookup"],
        input=question + "\n",
        text=True,
        check=True,
    )
    assert p.queries[0]["query"] == question


def test_route_approval_survives_config_and_recipe_changes(pilot):
    p = pilot
    p.select("--global")
    p.items = [item()]
    ref = first_handle(p.run())
    p.config = "b" * 64
    p.generation = "gen_changed"
    assert "Rejected bronze" in p.run()
    assert "Use purple" in p.run("codex", "open", ref)
    assert len(p.sends) == 1 and len(p.queries) == 2


@pytest.mark.parametrize(
    "route", [{}, {"text_retrieval_route_sha256": "e" * 64}, {"text_retrieval_route_sha256": None}]
)
def test_unapproved_route_stops_before_sending_personal_key_or_notes(pilot, route):
    p = pilot
    p.mode = "shared_key"
    key = p.home / "test-key"
    key.write_text("claude-test")
    key.chmod(0o600)
    p.select("--claude", p.topic.name, "--key-file", str(key))
    p.private_auth.clear()
    p.route = route
    assert "renew selection" in p.run(ok=False)
    assert not p.private_auth and not p.sends and not p.queries


def test_legacy_server_still_requires_the_exact_approved_identity(pilot):
    p = pilot
    p.route = {}
    p.select("--global")
    p.items = [item()]
    assert "Rejected bronze" in p.run()
    p.generation = "gen_changed"
    assert "renew selection" in p.run(ok=False)
    p.generation = "gen_test"
    p.config = "b" * 64
    assert "renew selection" in p.run(ok=False)
    assert len(p.queries) == 1


def test_upgrade_checks_only_the_identity_approved_for_that_api(pilot):
    p = pilot
    p.route = {}
    p.select("--global")
    p.items = [item()]
    p.route = {"text_retrieval_route_sha256": "d" * 64}
    assert "renew selection" in p.run(ok=False)  # Legacy approval cannot authorize a new route.

    # The operator verified both fingerprints before upgrading the service.
    path = p.state / "selection.json"
    grant = json.loads(path.read_bytes())
    grant["service"].update(p.route)
    path.write_text(json.dumps(grant))
    p.route = {}
    assert "Rejected bronze" in p.run()
    p.route = {"text_retrieval_route_sha256": "e" * 64}
    assert "renew selection" in p.run(ok=False)  # No fallback to matching old fingerprints.
    p.route = {"text_retrieval_route_sha256": "d" * 64}
    p.generation = "gen_changed"
    assert "Rejected bronze" in p.run()


def test_shared_key_reference_is_local_and_private(pilot):
    p = pilot
    p.mode = "shared_key"
    args = ("--claude", p.topic.name)
    preview = p.owner("select", "--port", str(p.server_port), *args)
    assert "shared_key" in preview and "Rejected bronze" in preview
    token = re.findall(r"--approve ([a-f0-9]+)", preview)[0]
    p.owner("select", "--port", str(p.server_port), *args, "--approve", token, ok=False)
    key = p.home / "test-key"
    key.write_text("test-only-" + "k" * 40)
    key.chmod(0o644)
    p.select(*args, "--key-file", str(key), ok=False)
    key.chmod(0o600)
    preview = p.select(*args, "--key-file", str(key))
    assert key.read_text() not in preview
    p.run()
    assert all(a is None for a in p.public_auth)
    assert set(p.private_auth) == {"Bearer " + key.read_text()}
    assert all(key.read_text() not in f.read_text() for f in p.state.glob("*.json*"))
    p.mode = "none"
    p.private_auth.clear()
    p.run(ok=False)
    assert not p.private_auth


@pytest.mark.parametrize("grant", [("--future", "claude"), ("--claude", "experiment.md")])
def test_key_file_cannot_be_previewed_as_a_note(pilot, grant):
    p = pilot
    p.mode = "shared_key"
    p.topic.write_text("synthetic-" + "k" * 40)
    p.topic.chmod(0o600)
    out = p.select(*grant, "--key-file", str(p.topic), ok=False)
    assert "key file" in out and p.topic.read_text() not in out
    assert not p.sends


def test_existing_selection_cannot_share_the_key_on_lookup_or_direct_read(pilot):
    p = pilot
    p.mode = "shared_key"
    key = p.claude / "new.md"
    key.write_text("synthetic-" + "k" * 40)
    key.chmod(0o600)
    p.select("--claude", p.topic.name, "--key-file", str(key))
    # A prior installer allowed directory grants covering the configured key.
    path = p.state / "selection.json"
    config = json.loads(path.read_bytes())
    config["named"]["claude"] = {}
    config["future"] = ["claude"]
    path.write_text(json.dumps(config))
    for args in [("lookup", QUESTION), ("direct", key.name)]:
        out = p.run("codex", *args, ok=False)
        assert "key file" in out and key.read_text() not in out
    assert not p.sends and not p.queries


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode 000 files")
def test_directory_grant_reports_unreadable_notes(pilot):
    p = pilot
    p.select("--future", "claude")
    p.topic.chmod(0)
    assert "unavailable" in p.run(ok=False)
    assert not p.sends and not p.queries
    (p.claude / "second.md").write_text("Readable")
    p.items = [item("Readable")]
    out = p.run()
    assert "unavailable" in out and "Readable" in out
    assert len(p.sends) == 1


@pytest.mark.parametrize("extra", ["cwd:\n", "thread_id:\n", "truncated"])
def test_automatic_grant_requires_an_unambiguous_complete_header(pilot, extra):
    p = pilot
    p.select("--future", "memories")
    prefix = p.summary.split("\n\n")[0] + "\n"
    if extra == "truncated":
        extra = " " * (8192 - len(prefix.encode())) + "tail\ncwd: /elsewhere\n"
    (p.v1 / "summary.md").write_text(prefix + extra + "\nOutside selection")
    assert "No shared note" in p.run("claude")
    assert not p.sends and not p.queries


def test_direct_read_does_not_require_an_available_service_key(pilot):
    p = pilot
    p.mode = "shared_key"
    key = p.home / "offline.key"
    key.write_text("synthetic-" + "k" * 40)
    key.chmod(0o600)
    p.select("--claude", p.topic.name, "--key-file", str(key))
    key.unlink()
    assert "Rejected bronze" in p.run("codex", "direct", p.topic.name)
    assert "unavailable" in p.run(ok=False)
    assert not p.sends and not p.queries


def test_personal_keys_cannot_cross_collections_or_fall_back_to_root(pilot):
    p = pilot
    p.mode = "shared_key"
    args = ["--future", "claude", "--codex", "memories/summary.md"]
    keys = {}
    for origin in ("claude", "codex"):
        key = keys[origin] = p.home / (origin + ".key")
        key.write_text(origin + "-test")
        key.chmod(0o600)
        args.extend(["--from-" + origin + "-key-file", str(key)])
    p.select(*args)
    assert not p.sends and not p.queries
    for wrong in ("codex-test", "admin-test"):
        keys["claude"].write_text(wrong)
        p.run("codex", ok=False)
        assert not p.sends and not p.queries
        p.select(*args, ok=False)
    keys["claude"].write_text("claude-test")
    for caller, author, text in (
        ("codex", "claude", "Rejected bronze."),
        ("claude", "codex", "Rejected ocean after 53 ms."),
    ):
        p.private_auth.clear()
        p.items = [item(text, source=f"res_{len(p.rows)}")]
        out = p.run(caller)
        assert text in out
        handle = first_handle(out)
        assert text in p.run(caller, "open", handle)
        assert set(p.private_auth) == {"Bearer " + author + "-test"}
        assert p.queries[-1]["user_id"].endswith("-from-" + author)
        assert text not in p.run(author, "open", handle, ok=False)
    assert len(p.sends) == len(p.queries) == 2
    keys["claude"].unlink()
    p.run("codex", ok=False)
    assert len(p.queries) == 2
    assert not any(p.public_auth)


def test_global_skills_cross_projects_without_checkout_or_self_search(pilot):
    p = pilot
    elsewhere = p.home / "not-a-repository"
    elsewhere.mkdir()
    p.topic.unlink()
    p.select("--global")
    homes = {host: str((p.home / f".{host}").resolve()) for host in ("claude", "codex")}
    prefix = hashlib.sha256(json.dumps(homes, sort_keys=True).encode()).hexdigest()[:16]
    users = json.loads((p.state / "selection.json").read_bytes())["users"]
    assert users == {"claude": f"{prefix}-claude", "codex": f"{prefix}-codex"}
    # A new Claude project, with no matching checkout and only an index note.
    folder = p.claude.parents[1] / "old-project" / "memory"
    folder.mkdir(parents=True)
    (folder / "MEMORY.md").write_text("Use violet after the spool trial.")
    (folder / "CLAUDE.md").write_text("INSTRUCTION")
    (folder / "linked.md").symlink_to(p.v1 / "summary.md")
    (p.claude.parents[1] / "alias").symlink_to(folder.parent, target_is_directory=True)
    p.items = [item("Use violet")]
    out = p.run("codex", cwd=elsewhere)
    assert "old-project" in out and "Use violet" in out
    ref = first_handle(out)
    assert "spool trial" in p.run("codex", "open", ref)
    assert len(p.sends) == 1 and p.sends[0][-1]["text"] == (folder / "MEMORY.md").read_text()
    assert p.queries[0]["user_id"] == users["claude"]
    assert "violet" in p.run("codex", "direct", "MEMORY.md", cwd=elsewhere)
    p.run("claude", "direct", "MEMORY.md", ok=False)
    p.items = [item("Rejected ocean after 53 ms.", source="res_1")]
    out = p.run("claude", cwd=elsewhere)
    assert "53 ms" in out and str(p.project) in out and "violet" not in out
    assert p.queries[-1]["user_id"] == users["codex"]
    p.run("claude", "open", ref, ok=False)
    assert len(p.sends) == len(p.queries) == 2
    (folder / "MEMORY.md").unlink()
    p.run("codex", "open", ref, ok=False)
    assert "No shared note" in p.run("codex", cwd=elsewhere)


def test_global_selection_cannot_widen_a_narrow_grant_by_accident(pilot):
    p = pilot
    p.select("--claude", "experiment.md")
    p.select("--global", "--claude", "experiment.md", ok=False)
    p.run(cwd=p.home, ok=False)
    assert not p.queries and not p.sends


def test_global_repeat_reuses_paged_searchable_notes_and_rechecks_hits(pilot):
    p = pilot
    for i in range(5):
        (p.claude / f"other-{i}.md").write_text(f"Trial {i}")
    p.select("--global")
    p.items = [item()]
    assert "bronze" in p.run()
    assert len(p.sends) == 6
    p.reads.clear()
    assert "bronze" in p.run()
    assert len(p.sends) == 6
    assert len(p.reads) == 3  # two pages and one current citation
    p.topic.write_text("Rejected silver.")
    p.items = [item("Rejected silver.", revision=2)]
    assert "silver" in p.run()
    assert len(p.sends) == 7 and p.sends[-1][0] == "PUT"
    p.searchable = False
    assert "not searchable" in p.run(ok=False)


def test_global_codex_uses_header_without_git_and_omits_conflicting_copies(pilot):
    p = pilot
    p.select("--global")
    (p.v2 / "conflict.md").write_text(p.summary + " changed")
    old = p.summary.replace(THREAD, "b5142d35-9091-41db-a537-c127a51ea7ff").replace(
        str(p.project), "/old/removed-project"
    )
    (p.v1 / "old.md").write_text(old)
    p.items = [item("Rejected ocean after 53 ms.")]
    out = p.run("claude")
    assert "removed-project" in out and "conflicting" in out
    assert len(p.sends) == 1 and p.sends[0][-1]["text"] == old


def test_global_conflict_excludes_all_copies_and_preserves_unrelated_threads(pilot):
    p = pilot
    (p.v1 / "other.md").write_text(p.summary + " conflict")
    (p.v2 / "retry.md").write_text(p.summary)
    (p.v2 / "no-cwd.md").write_text(
        "thread_id: 57937691-075f-4d52-b724-76a34d846c30\n\nNew results."
    )
    preview = p.select("--global")
    assert "conflicting" in preview and "Rejected ocean" not in preview
    p.items = [item("New results.")]
    out = p.run("claude")
    assert "New results." in out and "conflicting" in out
    assert len(p.sends) == 1 and "ocean" not in p.sends[0][-1]["text"]


@pytest.mark.parametrize("caller,origin", [("claude", "codex"), ("codex", "claude")])
def test_global_selection_survives_device_renumbering_but_rejects_replaced_home(
    pilot, caller, origin
):
    p = pilot
    p.select("--global")
    home = p.home / f".{origin}"
    if not hasattr(home.stat(), "st_birthtime"):
        pytest.skip("requires a filesystem reporting creation time")
    # Simulate only the home volume's device number changing across a boot.
    probe = """
import runpy, sys
from pathlib import Path
from types import SimpleNamespace
home = Path(sys.argv[1])
original = Path.stat
def stat(path, *args, **kwargs):
    info = original(path, *args, **kwargs)
    if path == home:
        return SimpleNamespace(st_dev=info.st_dev + 2, st_ino=info.st_ino,
            st_mode=info.st_mode, st_birthtime=info.st_birthtime)
    return info
Path.stat = stat
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    p.items = [item("Rejected ocean after 53 ms." if caller == "claude" else "Rejected bronze.")]
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            probe,
            home,
            p.home / f".{caller}/skills/oam-cross-memory/handoff.py",
            "lookup",
            QUESTION,
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert p.items[0]["text"] in result.stdout
    home.rename(p.home / "previous")
    home.mkdir()
    assert "home changed" in p.run(caller, ok=False)
    assert len(p.sends) == len(p.queries) == 1


def test_codex_document_keeps_native_time_and_text_across_revisions(pilot):
    p = pilot
    path = p.v1 / "summary.md"
    original = p.summary.replace("cwd:", "updated_at: 2026-12-29T14:39:20.123456+08:00\ncwd:")
    path.write_bytes(original.replace("\n", "\r\n").encode())
    p.select("--global")
    p.run("claude")
    assert p.sends[0][0] == "POST"
    assert p.sends[0][-1]["source_updated_at"] == "2026-12-29T06:39:20.123456+00:00"
    assert p.sends[0][-1]["text"].encode() == path.read_bytes()
    path.write_text(original.replace("14:39:20.123456+08:00", "07:00:00Z"))
    p.run("claude")
    assert p.sends[1][0] == "PUT" and p.sends[1][3] == "1"
    assert p.sends[1][-1]["source_updated_at"] == "2026-12-29T07:00:00+00:00"
    p.run("claude")
    assert len(p.sends) == 2


@pytest.mark.parametrize(
    "header",
    [
        "",
        "updated_at: yesterday\n",
        "updated_at: 2026-12-29T06:39:20\n",
        "updated_at: 2026-12-29T06:39:20Z\nupdated_at: 2026-12-30T06:39:20Z\n",
    ],
)
def test_unknown_source_time_never_uses_body_file_clock_or_claude_text(pilot, header):
    p = pilot
    body = "\nupdated_at: 2026-12-28T01:02:03Z\n"
    (p.v1 / "summary.md").write_text(header + p.summary + body)
    p.topic.write_text(body + "\nClaude experiment")
    p.select("--global")
    p.run("claude")
    p.run("codex")
    assert len(p.sends) == 2
    assert all("source_updated_at" not in send[-1] for send in p.sends)


@pytest.mark.parametrize("prefix", ["# Example\n", f"thread_id: {THREAD}\n"])
def test_named_markdown_without_a_complete_codex_header_has_no_source_time(pilot, prefix):
    p = pilot
    text = prefix + "updated_at: 2026-12-29T07:00:00Z\n"
    (p.v1 / "summary.md").write_text(text)
    p.select("--codex", "memories/summary.md")
    p.run("claude")
    assert p.sends[0][-1]["text"] == text
    assert "source_updated_at" not in p.sends[0][-1]


def test_legacy_codex_source_gets_one_conditional_timestamp_repair(pilot):
    p = pilot
    path = p.v1 / "summary.md"
    path.write_text("updated_at: 2026-12-29T06:39:20Z\n" + p.summary)
    p.select("--global")
    p.run("claude")
    # Simulate a pre-upgrade receipt and the same bytes indexed without metadata.
    receipt = next(p.state.glob("note-*.json"))
    accepted = json.loads(receipt.read_bytes())["accepted"]
    receipt.write_text(json.dumps({"accepted": accepted}))
    p.times["res_0"] = None
    p.override = {"active_version": 2}
    assert "conflict" in p.run("claude", ok=False)
    p.override = {"metadata": {"source_updated_at": "2026-12-30T00:00:00Z"}}
    assert "conflict" in p.run("claude", ok=False)
    p.override = {}
    p.status = "processing"
    assert "pending" in p.run("claude", ok=False)
    p.status = "succeeded"
    assert len(p.sends) == 1
    p.drop = "after"
    p.run("claude", ok=False)
    assert p.sends[-1][0] == "PUT" and p.sends[-1][3] == "1"
    assert p.sends[-1][-1]["text"] == path.read_text()
    assert p.times["res_0"] == "2026-12-29T06:39:20+00:00"
    p.run("claude")
    receipt.unlink()
    p.times["res_0"] = "2026-12-29T06:39:20Z"
    p.run("claude")
    p.run("claude")
    assert len(p.sends) == 2


@pytest.mark.parametrize("disable", [False, True])
def test_legacy_pending_create_replays_original_before_timestamp_repair(pilot, disable):
    p = pilot
    path = p.v1 / "summary.md"
    path.write_text("updated_at: 2026-12-29T06:39:20Z\n" + p.summary)
    p.select("--global")
    p.drop = "before"
    p.run("claude", ok=False)
    receipt = next(p.state.glob("note-*.json"))
    record = json.loads(receipt.read_bytes())
    record.pop("generation", None)  # Legacy pending requests predate create generations.
    pending = record["pending"]
    body = pending["body"]
    del body["source_updated_at"]
    legacy = f"{body['labels'][0]}:0:{pending['sha256']}:{path.name}"
    pending["key"] = "cross-" + hashlib.sha256(legacy.encode()).hexdigest()
    assert p.sends[0][2] != pending["key"]
    receipt.write_text(json.dumps(record))
    if disable:
        p.owner("disable")
        p.select("--global")
    p.run("claude")
    assert p.sends[-1][2:] == (pending["key"], None, body)
    p.run("claude")
    assert p.sends[-1][0] == "PUT" and p.sends[-1][3] == "1"
    assert p.times["res_0"] == "2026-12-29T06:39:20+00:00"
    assert len(p.ops) == 2


def test_recent_question_uses_default_recall_and_preserves_server_order(pilot):
    p = pilot
    p.select("--global")
    question = "what's the recent codex memory on open-agent-memory"
    (p.v1 / "summary.md").write_text(
        p.summary.replace("cwd:", "updated_at: 2026-12-27T12:00:00Z\ncwd:")
    )
    (p.v1 / "z.md").write_text(
        "thread_id: 65e1070d-0427-4a29-97f2-c68e96063920\n"
        "updated_at: 2026-12-29T12:00:00Z\ncwd: /library/open-agent-memory\n\nNewer note."
    )
    p.items = [item("Rejected ocean after 53 ms."), item("Newer note.", source="res_1")]
    out = p.run("claude", "lookup", question)
    assert out.index("Rejected ocean") < out.index("Newer note.")
    assert "updated 2026-12-29T12:00:00+00:00" in out
    user = p.sends[0][1].split("/")[3]
    assert re.fullmatch(r"[0-9a-f]{16}-codex", user)
    assert p.queries == [{"user_id": user, "query": question, "include": {"chunks": True}}]
    p.reads.clear()
    assert p.run("claude", "lookup", question) == out
    assert len(p.sends) == 2 and len(p.reads) == 3  # One list and two citation rechecks.
    handle = re.findall(r"open ([a-f0-9]{24})", out)[-1]
    assert "Newer note." in p.run("claude", "open", handle)


def test_retired_recent_command_never_reads_or_writes_oam(pilot):
    p = pilot
    p.select("--global")
    p.run("claude", "recent", p.project.name, ok=False)
    assert not p.reads and not p.sends and not p.queries


def test_configured_retry_count_does_not_block_standalone_lookup(pilot):
    p = pilot
    p.attempts = 3
    p.select("--global")
    p.items = [item()]
    out = p.run()
    assert "Rejected bronze" in out
    handle = first_handle(out)
    assert "Use purple" in p.run("codex", "open", handle)
    assert len(p.sends) == len(p.queries) == 1
    p.mode = "api_key"
    p.select("--global", ok=False)


def test_global_direct_disambiguates_only_exact_approved_paths(pilot):
    p = pilot
    first = p.claude / "MEMORY.md"
    second = p.claude.parents[1] / "another project" / "memory" / "MEMORY.md"
    second.parent.mkdir(parents=True)
    first.write_text("First project note")
    second.write_text("Second project note")
    p.select("--global")
    p.public_auth.clear()  # Setup already checked the service identity.
    outside = p.project / "MEMORY.md"
    outside.write_text("Not a memory")
    assert "ambiguous" in p.run("codex", "direct", first.name, ok=False)
    for target in (first, second):
        assert target.read_text() in p.run("codex", "direct", str(target))
    for denied in (outside, p.v1 / "summary.md", second.parent / ".." / "memory" / second.name):
        assert "ambiguous" in p.run("codex", "direct", str(denied), ok=False)
    assert "ambiguous" in p.run("claude", "direct", str(second), ok=False)
    assert not p.public_auth and not p.reads and not p.sends and not p.queries


@pytest.fixture
def dated_notes(pilot):
    p = pilot
    p.scope = "/library/open-agent-memory"
    p.question = "what's the recent codex memory on open-agent-memory"
    p.latest = ("claude", "lookup", "--latest", "open-agent-memory")
    p.select("--global")
    for name, number, cwd, day, text in (
        ("summary", 1, p.scope, 27, "Earlier note."),
        ("z", 2, p.scope, 29, "Newer note."),
        ("zz", 3, "/library/another", 30, "Different project."),
    ):
        (p.v1 / f"{name}.md").write_text(
            f"thread_id: 65e1070d-0427-4a29-97f2-c68e9606392{number}\n"
            f"updated_at: 2026-12-{day}T12:00:00Z\ncwd: {cwd}\n\n{text}"
        )
    p.diagnostics = {"resource_order": {"status": "ok", "dated": 2, "undated": 0}}
    p.items = [
        dict(
            item(text, source=rid),
            time_evidence=[{"role": "updated", "at": f"2026-12-{day}T12:00:00Z"}],
        )
        for rid, text, day in (("res_1", "Newer note.", 29), ("res_0", "Earlier note.", 27))
    ]
    return p


def test_latest_preserves_the_full_leading_passage(dated_notes):
    p = dated_notes
    text = "Updated measurement. " * 140
    note = p.v1 / "z.md"
    note.write_text(note.read_text().replace("Newer note.", text))
    p.items[0]["text"] = text
    out = p.run(*p.latest, p.question)
    assert text in out and "excerpt" not in out


def test_latest_scopes_sync_and_reuses_labels_and_receipts(dated_notes):
    p = dated_notes
    out = p.run(*p.latest, stdin=p.question + "\n")
    assert out.index("Newer note.") < out.index("Earlier note.")
    assert "2026-12-29T12:00:00+00:00" in out and p.scope in out
    assert len(p.sends) == 2 and all(p.scope in s[-1]["text"] for s in p.sends)
    series = "series:" + hashlib.sha256(p.scope.encode()).hexdigest()
    user = p.sends[0][1].split("/")[3]
    assert p.queries == [
        {
            "user_id": user,
            "query": p.question,
            "include": {"chunks": True},
            "order_by": "source_updated_at_desc",
            "resource_labels": [series],
        }
    ]
    assert all(series in row["labels"] for row in p.rows.values())
    updates = len(p.label_updates)
    assert p.run(*p.latest, p.question) == out
    assert len(p.queries) == 2 and len(p.sends) == 2 and len(p.label_updates) == updates
    ref = re.findall(r"open ([a-f0-9]{24})", out)[0]
    assert "Newer note." in p.run("claude", "open", ref)


def test_latest_removes_only_a_deleted_thread_in_the_requested_project(dated_notes):
    p = dated_notes
    p.run("claude")
    p.run(*p.latest, p.question)
    (p.v1 / "z.md").unlink()
    (p.v1 / "zz.md").unlink()
    p.items.pop(0)
    p.diagnostics["resource_order"]["dated"] = 1
    assert "Earlier note." in p.run(*p.latest, p.question)
    assert [rid for _, rid in p.deleted] == ["res_1"]
    p.run("claude")
    assert [rid for _, rid in p.deleted] == ["res_1", "res_2"]


def test_latest_syncs_missing_named_summary_when_another_dated_note_remains(dated_notes):
    p = dated_notes
    for name in ("summary.md", "z.md"):
        path = p.v1 / name
        path.write_text(path.read_text().replace(p.scope, str(p.project.resolve())))
    p.select("--codex", "memories/summary.md", "--codex", "memories/z.md")
    args = ("claude", "lookup", "--latest", p.project.name, p.question)
    p.run(*args)
    (p.v1 / "z.md").unlink()
    p.items.pop(0)
    p.diagnostics["resource_order"]["dated"] = 1
    assert "Earlier note." in p.run(*args)
    assert [rid for _, rid in p.deleted] == ["res_1"]


def test_latest_adds_labels_to_existing_notes_without_replacement(dated_notes):
    p = dated_notes
    p.run("claude")
    row = next(iter(p.rows.values()))
    row["labels"].append("keep")
    before = row["labels"].copy()
    p.override = {"labels": before}
    assert "label" in p.run(*p.latest, p.question, ok=False)
    assert len(p.queries) == 1
    p.override = {}
    assert "Newer note." in p.run(*p.latest, p.question)
    assert row["labels"] == [*before, "series:" + hashlib.sha256(p.scope.encode()).hexdigest()]
    assert len(p.ops) == len(p.sends) == 3


def test_replacing_a_dated_note_keeps_project_and_unrelated_labels(dated_notes):
    p = dated_notes
    p.run(*p.latest, p.question)
    key = next(k for k, row in p.rows.items() if row["resource_id"] == "res_1")
    p.rows[key]["labels"].append("keep")
    before = p.rows[key]["labels"].copy()
    path = p.v1 / "z.md"
    path.write_text(path.read_text() + " Revised.")
    p.items[0]["citations"][0]["source_version"] = 2
    p.run("claude")
    assert p.rows[key]["active_version"] == 2
    assert p.rows[key]["labels"] == before
    assert "Newer note." in p.run(*p.latest, p.question)
    assert p.rows[key]["labels"] == before


def test_latest_requires_exact_unique_project_and_known_dates(dated_notes):
    p = dated_notes
    path = p.v1 / "zz.md"
    path.write_text(path.read_text().replace("/library/another", "/other/open-agent-memory"))
    for name in ("open-agent-memory", "open-agent", "/library/../library/open-agent-memory"):
        assert "project" in p.run("claude", "lookup", "--latest", name, p.question, ok=False)
    assert "undated" in p.run(
        "codex", "lookup", "--latest", p.claude.parent.name, QUESTION, ok=False
    )
    assert not p.sends and not p.queries
    assert "Newer note." in p.run("claude", "lookup", "--latest", p.scope, p.question)
    path = p.v1 / "z.md"
    path.write_text(path.read_text().replace("updated_at:", "unknown:"))
    assert "undated" in p.run("claude", "lookup", "--latest", p.scope, p.question, ok=False)
    assert len(p.queries) == 1


@pytest.mark.parametrize(
    "failure", ["older", "invalid", "date", "missing", "partial", "budget", "pending", "stale"]
)
def test_latest_never_promotes_an_older_passage(dated_notes, failure):
    p = dated_notes
    if failure == "older":
        p.items.reverse()
    elif failure == "invalid":
        p.items[0]["text"] = "Unapproved."
    elif failure == "date":
        p.items[0]["time_evidence"] = []
    elif failure == "missing":
        p.diagnostics["resource_order"]["dated"] = 1
    elif failure == "partial":
        p.diagnostics["partial"] = True
    elif failure == "budget":
        p.diagnostics["resource_order"]["status"] = "budget"
        p.items = []
    elif failure == "pending":
        p.status = "processing"
    elif failure == "stale":

        def change():
            next(row for row in p.rows.values() if row["resource_id"] == "res_1")[
                "active_version"
            ] = 2

        p.on_recall = change
    out = p.run(*p.latest, p.question, ok=False)
    assert "Earlier note." not in out and "Newer note." not in out
    assert len(p.queries) == (0 if failure == "pending" else 1)


def test_latest_refuses_unsupported_server_before_any_write(dated_notes):
    p = dated_notes
    p.ordered = False
    assert "unsupported" in p.run(*p.latest, p.question, ok=False)
    assert not (p.sends or p.label_updates or p.queries)
    assert "Newer note." in p.run("claude")
    assert len(p.queries) == 1 and "order_by" not in p.queries[0]


def test_latest_rejection_never_falls_back_to_ranked_search(dated_notes):
    p = dated_notes
    p.http = 422
    assert "unavailable" in p.run(*p.latest, p.question, ok=False)
    assert len(p.queries) == 1 and p.queries[0]["query"] == p.question


def test_latest_reports_only_older_omissions_and_checks_label_after_recall(dated_notes):
    p = dated_notes
    p.items.pop()
    p.diagnostics["context_budget"] = {"omitted_ids": ["older"]}
    out = p.run(*p.latest, p.question)
    assert "Newer note." in out and out.count("omitted") == 1

    def revoke():
        row = next(row for row in p.rows.values() if row["resource_id"] == "res_1")
        row["labels"] = [row["labels"][0]]

    p.on_recall = revoke
    assert "label" in p.run(*p.latest, p.question, ok=False)
