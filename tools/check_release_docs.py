"""Check that each new product version has release notes."""

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

HISTORICAL_PRODUCT_TAG = "v0.0.1"  # Released before this check existed.


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def project_version(content: str) -> str:
    version = tomllib.loads(content)["project"]["version"]
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*", version):
        raise ValueError("Invalid project version")
    return version


def release_prose(notes: str) -> str:
    notes = re.sub(r"<!--.*?-->", "", notes, flags=re.S)
    lines = []
    fence = ""
    for line in notes.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif not fence:
            lines.append(line)
    return "\n".join(lines)


def check_release_notes(base: str, require_version_change: bool) -> None:
    base_sha = git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
    previous = project_version(git("show", f"{base_sha}:pyproject.toml"))
    version = project_version(Path("pyproject.toml").read_text())
    if version == previous:
        if require_version_change:
            raise ValueError(
                "Select a base from the previous product release, before the version bump"
            )
        print(f"Product version unchanged ({version}).")
        return

    notes_path = Path(f"docs/releases/{version}.md")
    if not notes_path.is_file():
        raise ValueError(f"Missing release notes: {notes_path}")
    changes = re.search(
        r"^ {0,3}##[ \t]+Changes[ \t]*\n(.*?)(?=^ {0,3}#{1,2}[ \t]|\Z)",
        release_prose(notes_path.read_text()),
        re.M | re.S,
    )
    if not changes or not changes[1].strip() or "TODO" in changes[1]:
        raise ValueError(f"{notes_path}: describe user-visible changes under '## Changes'")
    print(f"Release {version}: notes present in {notes_path}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", help="Previous release tag or PR base commit (requires full tags)"
    )
    parser.add_argument(
        "--require-version-change", action="store_true", help="Reject unchanged versions"
    )
    args = parser.parse_args()
    try:
        base = args.base or git("describe", "--tags", "--match", "v[0-9]*", "--abbrev=0")
        require_version_change = args.require_version_change
        if not args.base and base != HISTORICAL_PRODUCT_TAG:
            tagged_commit = git("rev-parse", "--verify", f"refs/tags/{base}^{{commit}}")
            if tagged_commit == git("rev-parse", "HEAD"):
                version = project_version(Path("pyproject.toml").read_text())
                if base != f"v{version}":
                    raise ValueError("Product tag and project version disagree")
                base = git("describe", "--tags", "--match", "v[0-9]*", "--abbrev=0", "HEAD^")
                require_version_change = True
        check_release_notes(base, require_version_change)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        print(
            f"Release notes check failed: {detail}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
