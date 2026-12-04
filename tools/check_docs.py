"""Check the line counts and structure of tracked documentation translations."""

import argparse
import re
import subprocess
import sys
from io import StringIO
from pathlib import Path

from check_release_docs import DOCUMENT_SUFFIXES

DOC_SUFFIXES = DOCUMENT_SUFFIXES | {".mdx"}
TRANSLATION_SUFFIX = re.compile(r"_(?:CN|JA)$", re.IGNORECASE)
MARKDOWN_MARKER = re.compile(r"^\s*(#{1,6}(?=\s)|[-+*](?=\s)|\d+[.)](?=\s)|\||>{1,})")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def git_paths(*args: str) -> set[Path]:
    return {Path(name) for name in git(*args).decode().split("\0") if name}


def english_path(path: Path) -> Path:
    parent = path.parent.parts
    if parent[:2] in {("docs", "zh"), ("docs", "ja")}:
        parent = parent[:1] + parent[2:]
    return Path(*parent, TRANSLATION_SUFFIX.sub("", path.stem) + path.suffix)


def markdown_structure(lines: list[str]) -> list[str]:
    markers = []
    fence_marker = ""
    for line in lines:
        fence = FENCE.match(line)
        if fence and not fence_marker:
            fence_marker = fence[1]
            markers.append(fence_marker + fence[2].strip())
        elif fence and fence[1].startswith(fence_marker) and not fence[2].strip():
            markers.append(fence[1])
            fence_marker = ""
        elif not line.strip():
            markers.append("blank")
        else:
            marker = MARKDOWN_MARKER.match(line) if not fence_marker else None
            markers.append(marker[1] if marker else "text")
    return markers


def translation_errors(documents: dict[Path, str]) -> list[str]:
    errors = []
    for path in sorted(documents):
        source = english_path(path)
        if source == path:
            continue
        if source not in documents:
            errors.append(f"{path}: missing tracked English counterpart {source}")
            continue
        expected = StringIO(documents[source], newline=None).readlines()
        actual = StringIO(documents[path], newline=None).readlines()
        if len(expected) != len(actual):
            errors.append(f"{path}: {len(actual)} lines; {source}: {len(expected)} lines")
            continue
        if path.suffix.lower() in {".md", ".mdx"}:
            pairs = zip(markdown_structure(expected), markdown_structure(actual), strict=True)
            for number, (en_marker, local_marker) in enumerate(pairs, 1):
                if en_marker != local_marker:
                    errors.append(f"{path}:{number}: structure differs from {source}:{number}")
    return errors


def commit_id(ref: str) -> str:
    return git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def committed_documents(revision: str) -> dict[Path, str]:
    documents = {}
    for entry in git("ls-tree", "-r", "-z", revision).decode().split("\0"):
        meta, _, name = entry.partition("\t")
        path = Path(name)
        if (
            meta.startswith(("100644 blob ", "100755 blob "))
            and path.suffix.lower() in DOC_SUFFIXES
        ):
            documents[path] = git("show", f"{revision}:{name}").decode()
    return documents


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", help="Check committed docs instead of working files")
    parser.add_argument("--base", help="Skip the check if no docs changed from this commit")
    args = parser.parse_args()
    if args.base and not args.revision:
        parser.error("--base requires --revision")
    try:
        if args.revision:
            revision = commit_id(args.revision)
            if args.base and set(args.base) != {"0"}:
                base = commit_id(args.base)
                changed = git_paths(
                    "diff", "--no-renames", "--name-only", "-z", base, revision, "--"
                )
                if not any(path.suffix.lower() in DOC_SUFFIXES for path in changed):
                    return 0
            documents = committed_documents(revision)
        else:
            documents = {
                path: path.read_text(encoding="utf-8")
                for path in git_paths("ls-files", "-z")
                if path.suffix.lower() in DOC_SUFFIXES and path.is_file() and not path.is_symlink()
            }
        errors = translation_errors(documents)
        if errors:
            raise ValueError("\n".join(errors))
        translations = sum(path != english_path(path) for path in documents)
        print(f"Checked {len(documents)} tracked documents and {translations} translations.")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        detail = (
            (exc.stderr or exc.stdout).decode().strip()
            if isinstance(exc, subprocess.CalledProcessError)
            else str(exc)
        )
        print(detail, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
