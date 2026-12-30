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
                    "index_generation_id": "gen_test",
                    "limits": {"retry": {"max_attempts": peer.attempts}},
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
                if peer.mode == "shared_key" or any(owner == user for owner, _ in peer.rows):
                    return self.respond({"items": [], "next_after": None})
                return self.respond({"detail": {"code": "UserUnavailable"}}, 404)
            return self.respond({"items": [row], "next_after": None})
        op = url.path.split("/")[-1]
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
                        "context_budget": {"omitted_ids": peer.omitted},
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
            label = body["labels"][0]
            prev = peer.rows.get((user, label), {})
            version = prev.get("active_version", 0) + 1
            rid = prev.get("resource_id", f"res_{len(peer.rows)}")
            op = f"op_{len(peer.ops)}"
            peer.rows[user, label] = {
                "resource_id": rid,
                "labels": [label],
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

    do_PUT = do_POST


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
    peer.public_auth, peer.private_auth = [], []
    peer.config = "a" * 64
    peer.rows, peer.ops, peer.keys, peer.override, peer.receipt = {}, {}, {}, {}, {}
    peer.items, peer.queries, peer.sends, peer.reads, peer.omitted = [], [], [], [], []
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

    def execute(*args, ok=True, cwd=project):
        result = subprocess.run(args, capture_output=True, text=True, cwd=cwd, timeout=20)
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


def test_preview_fits_exact_character_limit_without_site_packages(pilot):
    p = pilot
    p.topic.write_text("界" * 2001)
    p.select("--claude", p.topic.name)
    p.items = [item("界")]
    header = p.run().removesuffix("界")
    text = "界" * (2000 - len(header))
    p.items = [item(text)]
    result = subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-S",
            p.home / ".codex/skills/oam-cross-memory/handoff.py",
            "lookup",
            QUESTION,
        ],
        text=True,
    )
    assert result == header + text
    p.items = [item(text + "界")]
    out = p.run()
    assert len(out) == 2000 and out.endswith("[shortened, open for details]")


def test_preview_is_bounded_and_fails_closed(pilot):
    p = pilot
    p.topic.write_text("测试🐈" * 1000 + " end")
    p.select("--claude", p.topic.name)
    mixed = item("unrelated")
    mixed["citations"] += item(source="wrong")["citations"]
    p.items = [mixed, item(p.topic.read_text()), item("end")]
    out = p.run()
    assert len(out) == 2000 and "shortened" in out and "more evidence omitted" in out
    event = json.loads((p.state / "events.jsonl").read_text().splitlines()[-1])
    assert event["characters"] == len(out) and "tokens" not in event
    ref = re.search(r"open ([a-f0-9]{24})", out)[1]
    assert p.topic.read_text() in p.run("codex", "open", ref)
    assert "unrelated" not in out
    p.items = [item("outside"), dict(item("UNWANTED"), citations=[])]
    p.omitted = ["p1"]
    out = p.run()
    assert "omitted" in out and "outside" not in out and "UNWANTED" not in out
    p.items = [item("end")]
    p.on_recall = lambda: p.topic.write_text("changed")
    assert "🐈" not in p.run(ok=False)
    p.config = "b" * 64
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
    assert out.count(" · open ") == 3 and "one two" not in out
    assert out.index("two\n\nthree") < out.index("\none") < out.index("\nfour")
    assert "omitted" in out and "three four" not in out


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
        handle = re.search(r"open ([a-f0-9]{24})", out)[1]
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
    ref = re.search(r"open ([a-f0-9]{24})", out)[1]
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
    user = p.sends[0][1].split("/")[3]
    assert re.fullmatch(r"[0-9a-f]{16}-codex", user)
    assert p.queries == [{"user_id": user, "query": question, "include": {"chunks": True}}]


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
    handle = re.search(r"open ([a-f0-9]{24})", out)[1]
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
