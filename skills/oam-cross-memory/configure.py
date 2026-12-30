"""Owner-only setup. Launch with Python 3.10 or later and -I."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from handoff import HOSTS, STATE, Client, skill_links  # noqa: E402
from notes import Stop, digest, directory_id, lock, project, save, scan  # noqa: E402


def install():
    links = skill_links()
    for link in links.values():
        if link.is_symlink() and link.resolve() == HERE:
            continue
        if link.is_symlink() or link.exists():
            raise Stop(f"existing skill at {link}, move it aside before installing")
    for link in links.values():
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.is_symlink():
            link.symlink_to(HERE, target_is_directory=True)
        print(link)


def project_selection(args):
    identity, top, trees = project(Path.cwd())
    chosen = sorted({top, *(str(Path(p).resolve(strict=True)) for p in args.worktree)})
    if not set(chosen) <= set(trees):
        raise Stop("unregistered worktree")
    base = HOSTS["claude"]
    settings = base / "settings.json"
    override = (
        json.loads(settings.read_text()).get("autoMemoryDirectory") if settings.exists() else None
    )
    custom = args.claude_directory or override
    slug = re.sub("[^a-zA-Z0-9]", "-", identity["main"])
    folder = Path(custom).expanduser() if custom else base / "projects" / slug / "memory"
    if not folder.is_absolute() or (custom and "claude" in args.future):
        raise Stop("use an absolute custom Claude directory with named files only")
    roots = {"claude": str(folder)}
    roots.update(
        {k: str(HOSTS["codex"] / k / "rollout_summaries") for k in ("memories", "memories_v2")}
    )
    if any(Path(r).is_relative_to(t) for r in (*roots.values(), str(STATE)) for t in trees):
        raise Stop("keep state and native notes outside all project checkouts")
    if folder.is_relative_to(HOSTS["codex"]) or folder.is_relative_to(base / "skills"):
        raise Stop("select a Claude memory directory outside skills and Codex")
    if len(set(roots.values())) != 3 or any(Path(r).resolve() != Path(r) for r in roots.values()):
        raise Stop("ambiguous or linked native directories")
    named: dict[str, dict[str, str | None]] = {k: {} for k in roots}
    named["claude"] = {n: None for n in args.claude}
    for path in args.codex:
        store, sep, name = path.partition("/")
        if not sep or store not in ("memories", "memories_v2"):
            raise Stop("use memories/FILE.md or memories_v2/FILE.md")
        named[store][name] = None
    if any(named[s] for s in args.future):
        raise Stop("choose either a directory grant or named files per store")
    if not any(named.values()) and not args.future:
        raise Stop("select at least one file or directory")
    key = digest(json.dumps(identity, sort_keys=True))[:16]
    users = {host: f"cross-{key}-from-{host}" for host in HOSTS}
    config = dict(
        project=identity,
        trees=chosen,
        roots=roots,
        directories={
            s: directory_id(Path(r)) for s, r in roots.items() if named[s] or s in args.future
        },
        named=named,
        future=sorted(set(args.future)),
        users=users,
        port=args.port,
        service=Client(args.port).identity(),
    )
    selected = {
        "claude" if store == "claude" else "codex"
        for store in roots
        if named[store] or store in args.future
    }
    return config, selected, trees


def selection(args):
    if args.global_notes:
        if args.claude_directory or args.worktree or args.future or args.claude or args.codex:
            raise Stop("choose global sharing or a project selection")
        homes = {host: str(path) for host, path in HOSTS.items()}
        if any(
            a.is_relative_to(b)
            for a, b in [
                (HOSTS["claude"], HOSTS["codex"]),
                (HOSTS["codex"], HOSTS["claude"]),
            ]
        ):
            raise Stop("global sharing needs separate native homes")
        key = digest(json.dumps(homes, sort_keys=True))[:16]
        config = {
            "global_homes": homes,
            "directories": {host: directory_id(path) for host, path in HOSTS.items()},
            "users": {host: f"{key}-{host}" for host in HOSTS},
            "port": args.port,
            "service": Client(args.port).identity(),
        }
        selected, trees = set(HOSTS), []
    else:
        config, selected, trees = project_selection(args)
    keys = {
        host: str(Path(file).expanduser())
        for host in HOSTS
        if (file := getattr(args, f"from_{host}_key_file"))
    }
    if args.key_file:
        if keys or len(selected) != 1:
            raise Stop("use a separate personal key file for each selected origin")
        keys[next(iter(selected))] = str(Path(args.key_file).expanduser())
    if keys:
        if config["service"]["auth_mode"] != "shared_key" or keys.keys() != selected:
            raise Stop("supply one personal key file per selected origin on keyed standalone")
        for host, file in keys.items():
            if any(Path(file).is_relative_to(t) for t in trees):
                raise Stop("keep the key file outside the checkout")
            client = Client(args.port, config["users"][host])
            client.use_personal_key(file)
            result = client.request("GET", client.base + "/resources")
            if not isinstance(result.get("items"), list):
                raise Stop("cannot verify collection access")
        config["key_files"] = keys
    warnings = set()
    samples: list[dict[str, str]] = []
    for host in HOSTS:
        notes, errors, _ = scan(config, host, preview=True)
        if errors and not args.global_notes:
            raise Stop(", ".join(sorted(errors)))
        warnings.update(errors)
        samples.extend(
            {"path": str(n.path), "sha256": n.sha, "preview": n.text[:600]} for n in notes.values()
        )
    preview = dict(selection=config, files=samples)
    if warnings:
        preview["warnings"] = sorted(warnings)
    token = digest(json.dumps(preview, sort_keys=True))[:24]
    if args.approve is None:
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        if args.global_notes:
            print("Global sharing covers current and future notes across all projects.")
        print("All listed files include future edits. Directory grants include eligible new notes.")
        print("Lookups remove matching OAM Resources when approved files are deleted.")
        print("Check Claude /memory, local embedding endpoint and both roles before sharing.")
        print("Evidence goes to the receiving model. OAM retains uploaded copies after disable.")
        print("To replace the selection, repeat the same command with --approve", token)
        return
    if token != args.approve:
        raise Stop("preview changed, review again")
    if config["service"]["auth_mode"] == "shared_key" and not keys:
        raise Stop("preview again with a personal key file for each selected origin")
    replace(config)


def replace(config):
    with lock(STATE / "selection.lock"):
        active = STATE / "selection.json"
        active.unlink(missing_ok=True)
        for path in STATE.glob("note-*.json"):
            record = json.loads(path.read_bytes())
            if "pending" in record:
                # Erase unsent text, retaining enough identity to reconcile a lost response.
                record["pending"].pop("body", None)
                save(path, record)
        if config:
            save(active, config)
        print("Selection active" if config else "Sharing disabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install")
    commands.add_parser("disable")
    command = commands.add_parser("select")
    command.add_argument(
        "--global",
        action="store_true",
        dest="global_notes",
        help="share both native memory stores across all projects",
    )
    command.add_argument("--port", type=int, default=17333)
    command.add_argument("--claude-directory")
    command.add_argument("--key-file", help="personal key for a single selected origin")
    for origin in HOSTS:
        command.add_argument(
            f"--from-{origin}-key-file",
            help=f"personal key for the {origin} notes collection",
        )
    for name in ("claude", "codex", "worktree"):
        command.add_argument("--" + name, action="append", default=[])
    command.add_argument(
        "--future",
        action="append",
        choices=["claude", "memories", "memories_v2"],
        default=[],
    )
    command.add_argument("--approve")
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        STATE.resolve() != STATE
        or STATE.stat().st_mode & 0o077
        or STATE.stat().st_uid != os.getuid()
    ):
        raise Stop("state must be a private directory owned by this account")
    if args.command == "install":
        install()
    elif args.command == "disable":
        replace(None)
    else:
        selection(args)


if __name__ == "__main__":
    try:
        main()
    except Stop as error:
        sys.exit(str(error))
    except (ValueError, OSError, KeyError):
        sys.exit("Setup unavailable. Check the host settings, local service and selected paths.")
