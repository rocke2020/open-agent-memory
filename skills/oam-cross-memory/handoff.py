"""On-demand cross-agent lookup for a trusted standalone loopback OAM instance."""

import http.client
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from notes import (  # noqa: E402
    Stop,
    current,
    digest,
    lock,
    save,
    scan,
    source_time,
    validate_checkout,
)

HOME = Path.home().resolve()
STATE = HOME / ".local/share/oam-cross-memory"
HOSTS = {
    "claude": Path(os.getenv("CLAUDE_CONFIG_DIR") or HOME / ".claude").resolve(),
    "codex": Path(os.getenv("CODEX_HOME") or HOME / ".codex").resolve(),
}
WAIT_SECONDS = 2.0
COMMANDS = ("lookup", "open", "direct")
OTHER = {"codex": "claude", "claude": "codex"}


def skill_links():
    # Resolve the skills parent, never the link that distinguishes the two callers.
    links = {host: (home / "skills").resolve() / "oam-cross-memory" for host, home in HOSTS.items()}
    if len(set(links.values())) != len(links):
        raise Stop("host launchers require distinct skill folders")
    return links


class Rejected(Stop):
    """The server rejected the body before acceptance."""


def read_key(path):
    file = Path(path)
    if file.resolve(strict=True) != file:
        raise Stop("use a canonical key file")
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as fd:
        info = os.fstat(fd.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise Stop("use an owner-only regular key file")
        key = fd.read().decode("ascii").rstrip("\r\n")
    if not key or not key.isprintable() or any(c.isspace() for c in key):
        raise Stop("invalid key file")
    return key


class Client:
    def __init__(self, port, user=None):
        self.port = port
        self.key: str | None = None
        self.user = user
        self.base = f"/v1/users/{quote(user, safe='')}" if user else ""
        self.stats: dict[str, Any] = {"writes": 0, "recalls": 0, "operations": []}

    def request(self, method, path, body=None, headers=None, first=False, require_denial=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            if self.key:
                headers = {**(headers or {}), "Authorization": "Bearer " + self.key}
            conn.request(
                method,
                path,
                json.dumps(body).encode() if body is not None else None,
                {"Content-Type": "application/json", **(headers or {})},
            )
            response = conn.getresponse()
            if response.status == 409:
                raise Stop("version conflict, reconcile before writing")
            if response.status in (413, 422):
                raise Rejected(f"request rejected (HTTP {response.status})")
            data = json.loads(response.read())
            if require_denial:
                if (
                    response.status == 403
                    and data.get("detail", {}).get("code") == "AdministrationDenied"
                ):
                    return {}
                raise Stop("require a collection-bound personal key")
            if (
                first
                and self.key is None
                and response.status == 404
                and data == {"detail": {"code": "UserUnavailable"}}
            ):
                return {"items": []}
            if response.status not in (200, 202) or not isinstance(data, dict):
                raise Stop(f"OAM unavailable (HTTP {response.status})")
            return data
        except (http.client.HTTPException, OSError, ValueError):
            raise Stop("OAM unavailable") from None
        finally:
            conn.close()

    def use_personal_key(self, file):
        self.key = read_key(file)
        # A standalone root key can also access the mapped collection.
        self.request("GET", "/v1/users?limit=1", require_denial=True)

    def identity(self, require_order=False):
        data = self.request("GET", "/v1/capabilities")
        if data["auth_mode"] not in ("none", "shared_key"):
            raise Stop("require standalone OAM")
        if require_order and data.get("features", {}).get("resource_update_order") is not True:
            raise Stop("latest lookup unsupported by this OAM service")
        return {k: data[k] for k in ("auth_mode", "config_sha256", "index_generation_id")}

    def remote_row(self, label, first):
        result = self.request("GET", self.base + "/resources?label=" + label, first=first)
        rows = result["items"]
        if not rows and not result.get("next_after"):
            return {}
        if len(rows) != 1 or result.get("next_after") or label not in rows[0]["labels"]:
            raise Stop("resource mapping conflict")
        return rows[0]

    def remote(self, label, first, series=None):
        row = self.remote_row(label, first)
        if series and series not in row.get("labels", []):
            raise Stop("project label missing, refresh required")
        return self.receipt(row) if row else {}

    def ensure_series(self, label, receipt, series):
        row = self.remote_row(label, False)
        if not row or self.receipt(row) != receipt:
            raise Stop("resource version conflict, refresh required")
        if series not in row["labels"]:
            labels = [*row["labels"], series]
            path = self.base + "/resources/" + quote(receipt["source_id"], safe="") + "/labels"
            self.stats["writes"] += 1
            saved = self.request("PUT", path, {"labels": labels})
            if saved.get("labels") != labels:
                raise Stop("project label update unconfirmed")

    def searchable_notes(self):
        # One paged list replaces a Resource and operation request per unchanged note.
        result = {}
        url = self.base + "/resources"
        seen = set()
        while True:
            page = self.request("GET", url, first=not seen)
            for row in page["items"]:
                for label in row["labels"]:
                    if (
                        label in result
                        or row["operation_status"] != "succeeded"
                        or row["source_searchable"] is not True
                    ):
                        result[label] = None
                    else:
                        result[label] = row
            after = page.get("next_after")
            if not after:
                return result
            if after in seen:
                raise Stop("invalid Resource page cursor")
            seen.add(after)
            url = self.base + "/resources?after=" + quote(after, safe="")

    @staticmethod
    def receipt(row):
        return {
            "source_id": row["resource_id"],
            "revision": row["active_version"],
            "operation_id": row["operation_id"],
            "sha256": row["sha256"],
        }

    def has_source_time(self, accepted, expected):
        # List responses omit metadata. Only older or recovered receipts need this read.
        url = self.base + "/resources/" + quote(accepted["source_id"], safe="")
        row = self.request("GET", url)
        if self.receipt(row) != accepted:
            raise Stop("resource version conflict, refresh required")
        if row["operation_status"] != "succeeded" or row["source_searchable"] is not True:
            self.ready(accepted, 0, False)
            raise Stop("resource changed, refresh required")
        if not isinstance(row.get("metadata"), dict):
            raise Stop("resource metadata unavailable")
        value = row["metadata"].get("source_updated_at")
        if value is None:
            return False
        if source_time(value) != expected:
            raise Stop("resource timestamp conflict, reconcile before writing")
        return True

    def ready(self, receipt, deadline, new):
        operation = receipt["operation_id"]
        while True:
            result = self.request("GET", self.base + "/operations/" + quote(operation, safe=""))
            if not all(result[k] == receipt[k] for k in ("operation_id", "source_id", "revision")):
                raise Stop("operation conflict")
            status = result["status"]
            if status not in ("pending", "processing") or time.monotonic() >= deadline:
                break
            time.sleep(0.12)
        self.stats["operations"].append(
            {
                "id": operation,
                "status": status,
                "uploaded": new,
                "generation_tokens": result.get("usage", {}).get("total_tokens"),
                "embedding_tokens": result.get("embedding_usage", {}).get("total_tokens"),
            }
        )
        if status == "succeeded" and result["readiness"]["source_searchable"] is True:
            return
        if status in ("pending", "processing"):
            raise Stop("indexing pending")
        raise Stop("indexing failed or not searchable")

    def recall(self, question, series):
        self.stats["recalls"] += 1
        body = {"user_id": self.user, "query": question, "include": {"chunks": True}}
        if series:
            body.update(order_by="source_updated_at_desc", resource_labels=[series])
        try:
            result = self.request("POST", "/v1/recall", body)
        except Rejected as error:
            if series:
                raise Stop(f"latest lookup unavailable: {error}") from None
            raise
        diag = result["diagnostics"]
        self.stats.update(
            trace_id=result["trace_id"],
            generation_calls=diag["generative_calls"],
            query_embedding_tokens=diag.get("usage", {}).get("embedding", {}).get("total_tokens"),
        )
        if diag["generative_calls"] != 0 or not isinstance(result["items"], list):
            raise Stop("unexpected recall response")
        return result


def publication(client, label, note, previous, pending=None):
    revision = previous.get("revision", 0)
    body = {
        "title": note.path.name,
        "labels": [label],
        "text": note.text,
        "input_type": "document",
        "indexing_mode": "light",
        "update_mode": "replace",
    }
    if revision:
        body["user_id"] = client.user
    key = "cross-" + digest(f"{label}:{revision}:{note.sha}:{note.path.name}")
    # Rebuild a pre-upgrade pending request exactly, even after disable erased its body.
    if note.source_updated_at and not (pending and pending["key"] == key):
        body["source_updated_at"] = note.source_updated_at
        key = "cross-" + digest(f"{key}:{note.source_updated_at}")
    if revision and not (pending and pending["key"] == key):
        # OAM retains all existing labels on omission. Preserve older pending payloads verbatim.
        del body["labels"]
        key = "cross-" + digest(f"{key}:retain-labels")
    return {
        "body": body,
        "sha256": note.sha,
        "revision": revision + 1,
        "key": key,
    }


def sync(client, label, note, searchable):
    # Keep reconciliation, submission and local acceptance under the same note lock.
    path = STATE / f"note-{label}.json"
    with lock(path.with_suffix(".lock")):
        record = json.loads(path.read_bytes()) if path.exists() else {}
        accepted = record.get("accepted", {})
        pending = record.get("pending")
        dated = note.source_updated_at
        time_matches = not dated or record.get("source_updated_at") == dated
        if (
            not pending
            and accepted.get("sha256") == note.sha
            and accepted == searchable
            and time_matches
        ):
            return accepted, False, True
        established = STATE / f"collection-{client.port}-{client.user}"
        remote = client.remote(label, first=not accepted and not established.exists())
        if remote and not established.exists():
            established.touch()
        if not current(note):
            raise Stop("note changed, refresh required")
        if remote != accepted:
            recovered = (
                pending
                and remote
                and remote["sha256"] == pending["sha256"]
                and remote["revision"] == pending["revision"]
                and (not accepted or remote["source_id"] == accepted["source_id"])
            )
            if not recovered and (record or remote.get("sha256") != note.sha):
                raise Stop("resource mapping conflict, reconcile before writing")
            accepted = remote
            time_matches = not dated
            save(path, {"accepted": accepted})
            pending = None
        if not pending and accepted.get("sha256") == note.sha:
            if time_matches:
                return accepted, False, False
            if client.has_source_time(accepted, dated):
                save(path, {"accepted": accepted, "source_updated_at": dated})
                return accepted, False, True
            if not current(note):
                raise Stop("note changed, refresh required")
        request = publication(client, label, note, accepted, pending)
        if pending and (
            pending["key"] != request["key"] or ("body" in pending and pending != request)
        ):
            pending.pop("body", None)
            save(path, record)
            raise Stop("unresolved upload conflict, reconcile before writing")
        save(path, {"accepted": accepted, "pending": request})
        url = client.base + "/resources"
        headers = {"Idempotency-Key": request["key"]}
        if accepted:
            url += "/" + quote(accepted["source_id"], safe="")
            headers["If-Match"] = str(accepted["revision"])
        client.stats["writes"] += 1
        try:
            data = client.request("PUT" if accepted else "POST", url, request["body"], headers)
        except Rejected:
            if accepted:
                save(path, {"accepted": accepted})
            else:
                path.unlink()
            raise
        if (
            data["readiness"]["accepted"] is not True
            or data["revision"] != request["revision"]
            or not data["source_id"]
            or not data["operation_id"]
            or (accepted and data["source_id"] != accepted["source_id"])
        ):
            raise Stop("invalid acceptance receipt")
        established.touch()
        receipt = {k: data[k] for k in ("source_id", "operation_id", "revision")}
        receipt["sha256"] = note.sha
        save(
            path,
            {"accepted": receipt, "source_updated_at": request["body"].get("source_updated_at")},
        )
        return receipt, True, False


def eligible(item, ready):
    if item.get("kind") != "resource_passage" or not item.get("citations"):
        return None
    refs = item["citations"]
    entry = ready.get(refs[0].get("source_id"))
    if not entry:
        return None
    note, receipt, label = entry
    if not all(
        r.get("source_id") == receipt["source_id"]
        and r.get("source_version") == receipt["revision"]
        and (r.get("block") or r.get("passage_id"))
        for r in refs
    ):
        return None
    text = item.get("text")
    # Resource windows may join adjacent blocks with extra whitespace.
    if not text or not text.strip() or " ".join(text.split()) not in " ".join(note.text.split()):
        return None
    if not current(note):
        raise Stop("note changed, refresh required")
    citation = {
        "label": label,
        "receipt": receipt,
        "unit": item["unit_id"],
        "locators": [
            {k: r[k] for k in ("passage_id", "block", "start", "end") if k in r} for r in refs
        ],
    }
    return note, citation, text


def title(author, note, revision):
    name = f"{author} · {note.project} · {note.path.name} · revision {revision}"
    return f"[{name}]({note.path.as_uri()})"


def citation_header(author, note, citation):
    ref = digest(json.dumps(citation, sort_keys=True))[:24]
    header = title(author, note, citation["receipt"]["revision"]) + f" · open {ref}"
    return header, STATE / f"citation-{ref}.json"


def format_results(author, result, ready, errors, series):
    diag = result["diagnostics"]
    budget = diag.get("context_budget", {})
    entries = []
    if series:
        order = diag.get("resource_order", {})
        if order.get("status") == "budget":
            raise Stop("latest note exceeds the context budget")
        if (
            not result["items"]
            or order.get("status") != "ok"
            or order.get("dated") != len(ready)
            or order.get("undated") != 0
            or diag.get("partial")
            or diag.get("degraded")
        ):
            raise Stop("incomplete project recall, latest note unconfirmed")
        if len(result["items"]) < len(ready):
            errors.add("older evidence omitted")
    for item in result["items"]:
        entry = eligible(item, ready)
        if series:
            updates = [
                source_time(t.get("at"))
                for t in item.get("time_evidence", [])
                if t.get("role") == "updated"
            ]
            if not entry or updates != [entry[0].source_updated_at]:
                raise Stop("invalid dated evidence, latest note unconfirmed")
            if not entries and updates[0] != max(n.source_updated_at for n, _, _ in ready.values()):
                raise Stop("newest approved note missing")
        if entry:
            entries.append(entry)
    if not series and (budget.get("omitted_ids") or budget.get("source_omitted_ids")):
        errors.add("evidence omitted")
    if diag.get("partial") or diag.get("degraded"):
        errors.add("partial retrieval")
    prefix = "\n".join(sorted(errors))
    if not entries:
        return prefix or "No supporting passage found in the approved selection."
    passages = [prefix] if prefix else []
    for note, citation, text in entries:
        header, path = citation_header(author, note, citation)
        if series:
            header += f" · updated {note.source_updated_at}"
        save(path, citation)
        passages.append(f"{header}\n{text}")
    return "\n\n".join(passages)


def lookup(client, author, notes, errors, question, global_notes, series):
    ready = {}
    deadline = time.monotonic() + WAIT_SECONDS
    searchable = client.searchable_notes() if series or (global_notes and len(notes) > 1) else {}
    for label, note in notes.items():
        try:
            row = searchable.get(label)
            previous = client.receipt(row) if row else None
            receipt, new, verified = sync(client, label, note, previous)
            if not verified:
                client.ready(receipt, deadline, new)
            if series and (previous != receipt or series not in row["labels"]):
                client.ensure_series(label, receipt, series)
            ready[receipt["source_id"]] = (note, receipt, label)
        except Stop as error:
            errors.add(str(error))
    if not ready or (series and errors):
        raise Stop(", ".join(sorted(errors)))
    client.stats["refresh_ms"] = round(1000 * (time.monotonic() - deadline + WAIT_SECONDS))
    result = client.recall(question, series)
    checked = set()
    for item in result["items"]:
        if item.get("kind") != "resource_passage":
            continue
        for citation in item.get("citations") or ():
            source = citation.get("source_id")
            if source in ready and source not in checked:
                _, receipt, label = ready[source]
                if client.remote(label, False, series) != receipt:
                    raise Stop("resource version conflict, refresh required")
                checked.add(source)
    return format_results(author, result, ready, errors, series)


def expand(client, author, notes, ref):
    if not re.fullmatch("[a-f0-9]{24}", ref):
        raise Stop("invalid citation")
    citation = json.loads((STATE / f"citation-{ref}.json").read_bytes())
    receipt = citation["receipt"]
    label = citation["label"]
    note = notes.get(label)
    if not note or note.sha != receipt["sha256"] or client.remote(label, False) != receipt:
        raise Stop("citation changed or revoked, refresh required")
    client.ready(receipt, 0, False)
    if not current(note):
        raise Stop("note changed, refresh required")
    return title(author, note, receipt["revision"]) + "\n" + note.text


def project_notes(config, found, project):
    # A checkout grant identifies a single Git project. Global Codex notes carry native cwd.
    main = config.get("project", {}).get("main")
    paths = {main or n.project for n in found.values()}
    matches = {p for p in paths if project in (p, Path(p).name)}
    if not project or len(matches) != 1:
        raise Stop("missing or ambiguous approved project")
    path = matches.pop()
    notes = {k: n for k, n in found.items() if (main or n.project) == path}
    if any(not n.source_updated_at for n in notes.values()):
        raise Stop("undated project notes, latest note unconfirmed")
    if not Path(path).is_absolute():
        raise Stop("missing project directory")
    return notes, "series:" + digest(path)


def run(host, command, arg, stats, latest):
    author = OTHER.get(host)
    if not author or command not in COMMANDS or not arg.strip():
        raise Stop("unknown caller or invalid command")
    config_path = STATE / "selection.json"
    if not config_path.exists():
        raise Stop("sharing disabled")
    config = json.loads(config_path.read_bytes())
    if "global_homes" not in config:
        validate_checkout(config)
    found, errors = scan(config, author)
    series = None
    if latest is not None:
        if errors:
            raise Stop("incomplete selection: " + ", ".join(sorted(errors)))
        found, series = project_notes(config, found, latest)
    stats.update(author=author, selected=len(found))
    if not found:
        if errors and errors != {"missing or ineligible note"}:
            raise Stop(", ".join(sorted(errors)))
        if command != "lookup":
            raise Stop("no approved note")
        return "No shared note is available in the selection yet."
    if command == "direct":
        matches = [n for n in found.values() if arg in (n.path.name, str(n.path))]
        if len(matches) != 1 or not current(matches[0]):
            raise Stop("missing or ambiguous file")
        return f"Direct read · {author} · {matches[0].path.as_uri()}\n{matches[0].text}"
    client = Client(config["port"], config["users"][author])
    try:
        if client.identity(require_order=bool(series)) != config["service"]:
            raise Stop("service configuration changed, renew selection")
        if config["service"]["auth_mode"] == "shared_key":
            file = config.get("key_files", {}).get(author)
            if not file:
                raise Stop("renew selection with a personal key for each origin")
            client.use_personal_key(file)
        notes = {"xmem-" + digest(f"{client.port}:{client.user}:{k}"): n for k, n in found.items()}
        if command == "open":
            return expand(client, author, notes, arg)
        return lookup(client, author, notes, errors, arg, "global_homes" in config, series)
    finally:
        stats.update(client.stats)


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    latest = None
    if args[:2] == ["lookup", "--latest"]:
        latest = args[2] if len(args) > 2 else ""
        del args[1:3]
    if args == ["lookup"] and not sys.stdin.isatty():
        args.append(sys.stdin.read().removesuffix("\n"))
    if not STATE.is_dir():
        sys.exit("sharing disabled")
    start = time.monotonic()
    stats: dict[str, Any] = {
        "action": args[0] if len(args) == 2 and args[0] in COMMANDS else "invalid"
    }
    with lock(STATE / "selection.lock", shared=True):
        try:
            if len(args) != 2 or latest == "":
                raise Stop("use lookup [--latest PROJECT] QUESTION, open HANDLE or direct FILE")
            entry = Path(sys.argv[0]).absolute().parent
            link = entry.parent.resolve() / entry.name
            host = next((host for host, path in skill_links().items() if path == link), None)
            out = run(host, args[0], args[1], stats, latest)
            stats.update(characters=len(out), status="ok")
            print(out, end="")
            return 0
        except Stop as error:
            stats["status"] = str(error)
        except (ValueError, OSError, TypeError, KeyError, AttributeError, IndexError):
            stats["status"] = "unavailable or invalid response"
        finally:
            stats["elapsed_ms"] = round(1000 * (time.monotonic() - start))
            with (STATE / "events.jsonl").open("a") as log:
                log.write(json.dumps(stats) + "\n")
        print(stats["status"], file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
