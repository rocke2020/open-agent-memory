"""Local selection and native Markdown readers. No repository configuration is loaded."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID


class Stop(Exception):
    """A safe, displayable status. Never include native data or server error bodies."""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def save(path, data):
    # Same-directory atomic publication, including each complete pending request.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(json.dumps(data, ensure_ascii=False).encode())
            tmp.close()
            Path(tmp.name).replace(path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


@contextmanager
def lock(path, shared=False):
    with path.open("a") as fd:
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def project(cwd):
    def git(*args):
        result = subprocess.run(
            ["/usr/bin/git", *args],
            cwd=cwd,
            capture_output=True,
            timeout=5,
            env={
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
        )
        if result.returncode:
            raise Stop("unapproved Git project")
        return os.fsdecode(result.stdout).rstrip("\n")

    top, common = git(
        "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"
    ).splitlines()
    trees = [
        str(Path(line[9:]).resolve())
        for line in git("worktree", "list", "--porcelain", "-z").split("\0")
        if line.startswith("worktree ")
    ]
    common = Path(common).resolve(strict=True)
    # Reject bare and ambiguous layouts, including an unregistered clone of the same name.
    top = str(Path(top).resolve(strict=True))
    if (
        not trees
        or top not in trees
        or common != Path(trees[0]) / ".git"
        or not Path(cwd).resolve().is_relative_to(top)
    ):
        raise Stop("ambiguous Git project")
    return (
        {"common": str(common), "inode": common.stat().st_ino, "main": trees[0]},
        top,
        trees,
    )


def validate_checkout(config):
    identity, top, _ = project(Path.cwd())
    if config["project"] != identity or top not in config["trees"]:
        raise Stop("unapproved checkout")


EXCLUDED = {
    "agents.md",
    "agents.override.md",
    "claude.md",
    "claude.local.md",
    "skill.md",
    "raw_memories.md",
    "memory_summary.md",
}


def permitted(name, author, named):
    return (
        name == Path(name).name
        and name.endswith(".md")
        and not name.startswith(".")
        and not any(ord(c) < 32 for c in name)
        and name.casefold() not in EXCLUDED
        and (name.casefold() != "memory.md" or (author == "claude" and named))
    )


def source_time(value):
    if not isinstance(value, str):
        return None
    try:
        # Python 3.10 requires a numeric UTC offset.
        stamp = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc).isoformat()  # noqa: UP017 - Python 3.10
    except (ValueError, OverflowError):
        pass
    return None


def header(raw):
    lines = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0].decode("utf-8")
    ids = re.findall(r"^thread_id:[ \t]*(.*)$", lines, re.MULTILINE)
    paths = re.findall(r"^cwd:[ \t]*(.*)$", lines, re.MULTILINE)
    updates = re.findall(r"^updated_at:[ \t]*(.*)$", lines, re.MULTILINE)
    try:
        thread = str(UUID(ids[0].strip())) if len(ids) == 1 else None
    except ValueError:
        thread = None
    updated = source_time(updates[0].strip()) if len(updates) == 1 else None
    return thread, paths[0].strip() if len(paths) == 1 else None, updated


@dataclass(frozen=True)
class Note:
    path: Path
    key: str
    text: str
    directory: list[int]
    project: str
    source_updated_at: str | None = None

    @property
    def sha(self):
        return digest(self.text)


def directory_stat(root):
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or root.resolve(strict=True) != root:
        raise Stop("unavailable store")
    return info


def selection_id(info):
    # macOS can renumber mounted devices across boots. Creation time stays
    # with the directory, while its mtime changes on ordinary note edits.
    if hasattr(info, "st_birthtime"):
        return {"inode": info.st_ino, "created": info.st_birthtime}
    return [info.st_dev, info.st_ino]


def directory_id(root):
    return selection_id(directory_stat(root))


@contextmanager
def source(path, expected):
    # Hold the approved directory across the open, even if the path is replaced.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if (
            expected != [info.st_dev, info.st_ino]
            or path.parent.resolve(strict=True) != path.parent
        ):
            raise Stop("unavailable store, renew selection")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            meta = os.fstat(file.fileno())
            yield file if stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 else None
    finally:
        os.close(directory)


def read_note(config, store, root, directory, name, named):
    global_notes = "global_homes" in config
    path = root / name
    if not permitted(name, store, named or global_notes):
        return None
    origin = root.parent.name if global_notes else Path(config["project"]["main"]).name
    with source(path, directory) as f:
        if f is None:
            return None
        for key_file in (*config.get("key_files", {}).values(), config.get("key_file")):
            if key_file and (
                str(path) == key_file
                or (os.path.exists(key_file) and os.path.samefile(f.fileno(), key_file))
            ):
                raise Stop("keep the key file separate from selected notes")
        key = str(path)
        updated = None
        if store != "claude":
            # Stop at the native header. Never resolve a rollout_path or open a transcript.
            prefix = b""
            while len(prefix) < 8192:
                line = f.readline(8192 - len(prefix))
                prefix += line
                if line in (b"", b"\n", b"\r\n"):
                    break
            thread, cwd, updated = header(prefix)
            complete_header = thread and line in (b"\n", b"\r\n")
            if not complete_header:
                # A named file may be plain Markdown with no native metadata.
                updated = None
            if not named and not (
                complete_header and (global_notes or (cwd and Path(cwd).is_absolute()))
            ):
                return None
            if global_notes:
                origin = cwd or store
            elif cwd and Path(cwd).is_absolute():
                checkout = Path(cwd).resolve()
                if not any(checkout.is_relative_to(p) for p in config["trees"]):
                    return None
                try:
                    identity, top, _ = project(checkout)
                except (Stop, OSError, ValueError):
                    return None
                if identity != config["project"] or top not in config["trees"]:
                    return None
            key = thread or key
            f.seek(0)
        text = f.read().decode("utf-8")
    if not text.strip() or "\x00" in text:
        return None
    return Note(path, key, text, directory, origin, updated)


def stores(config, author):
    if "global_homes" in config:
        home = Path(config["global_homes"][author])
        if directory_id(home) != config["directories"][author]:
            raise Stop("native memory home changed, renew selection")
        if author == "claude":
            projects = home / "projects"
            if projects.is_dir() and not projects.is_symlink():
                for project_dir in sorted(projects.iterdir()):
                    if not project_dir.is_symlink() and project_dir.is_dir():
                        yield "claude", project_dir / "memory", {}, True
        else:
            for store in ("memories", "memories_v2"):
                yield store, home / store / "rollout_summaries", {}, True
        return
    for store in ["claude"] if author == "claude" else ["memories", "memories_v2"]:
        named = config["named"][store]
        future = store in config["future"]
        if named or future:
            yield store, Path(config["roots"][store]), named, future


class Inventory:
    """Approved locations observed before deduplication or project filtering."""

    def __init__(self):
        self.roots = {}
        self.copies = {}
        self.complete = True


def scan(config, author, preview=False):
    inventory = Inventory()
    found: dict[str, Note] = {}
    errors = set()
    conflicts = set()
    global_notes = "global_homes" in config
    for store, root, named, future in stores(config, author):
        try:
            if global_notes and (root.resolve() != root or not root.is_dir()):
                continue
            info = directory_stat(root)
            # Keep the live device and inode check on the opened descriptor.
            directory = [info.st_dev, info.st_ino]
            if not global_notes and selection_id(info) != config["directories"][store]:
                raise Stop("unavailable store")
            names = set(named)
            if future:
                names.update(
                    p.name for p in root.iterdir() if permitted(p.name, store, global_notes)
                )
            inventory.roots[root] = (selection_id(info), named, future, global_notes)
        except OSError:
            inventory.complete = False
            errors.add("unavailable store")
            continue
        for name in sorted(names):
            try:
                note = read_note(config, store, root, directory, name, name in named)
            except FileNotFoundError:
                if preview and name in named:
                    errors.add("missing or ineligible note")
                continue
            except (IsADirectoryError, UnicodeError):
                note = None
            except OSError as error:
                if name in named or error.errno != errno.ELOOP:
                    inventory.complete = False
                    errors.add("unavailable file")
                continue
            if not note:
                if name in named:
                    errors.add("missing or ineligible note")
                continue
            if name in named:
                if preview:
                    named[name] = note.key
                elif named[name] != note.key:
                    raise Stop("thread identity conflict, renew selection")
            inventory.copies.setdefault(note.key, {})[str(note.path)] = selection_id(info)
            if note.key in conflicts:
                continue
            previous = found.get(note.key)
            if previous and previous.text != note.text:
                if preview and not global_notes:
                    raise Stop(
                        "conflict between thread copies, select one file explicitly"
                        f" ({previous.path}, {note.path})"
                    )
                conflicts.add(note.key)
                del found[note.key]
                errors.add("conflicting Codex summaries omitted")
                continue
            found.setdefault(note.key, note)
    return found, errors, inventory


def current(note):
    try:
        with source(note.path, note.directory) as fd:
            return fd is not None and fd.read() == note.text.encode()
    except OSError:
        return False
