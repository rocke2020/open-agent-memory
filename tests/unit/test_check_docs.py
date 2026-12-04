"""Run the translation rules in an isolated Git repository."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools/check_docs.py"


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def run_check(root, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=root, capture_output=True, text=True
    )


@pytest.fixture
def docs_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    files = {
        "README.md": "# Guide\n\nUsage.\n",
        "README_CN.md": "# 指南\n\n用法。\n",
        "README_JA.md": "# ガイド\n\n使い方。\n",
        "docs/usage.md": "# Settings\n\nUsage.\n",
        "docs/zh/usage.md": "# 设置\n\n用法。\n",
        "docs/ja/usage.md": "# 設定\n\n使い方。\n",
        "docs/english-only.md": "# No translation yet\n",
        "app.py": "LIMIT = 1\n",
    }
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(content, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Docs", "-c", "user.email=docs@example.test", "commit", "-qm", "Base")
    return repo


def test_checks_tracked_translation_line_counts_structure_and_english_source(docs_repo):
    (docs_repo / "untracked_CN.md").write_text("ignored\n")
    clean = run_check(docs_repo)
    assert clean.returncode == 0, clean.stderr
    assert "4 translations" in clean.stdout

    (docs_repo / "README_JA.md").write_text("# Japanese\nOmitted blank and paragraph.\n")
    (docs_repo / "docs/zh/usage.md").write_text("## Wrong heading\n\nParagraph.\n")
    (docs_repo / "docs/usage.md").rename(docs_repo / "docs/renamed.md")
    broken = run_check(docs_repo)
    assert broken.returncode == 1
    assert "README_JA.md: 2 lines; README.md: 3 lines" in broken.stderr
    assert "docs/zh/usage.md: missing tracked English counterpart docs/usage.md" in broken.stderr

    (docs_repo / "docs/renamed.md").rename(docs_repo / "docs/usage.md")
    assert (
        "docs/zh/usage.md:1: structure differs from docs/usage.md:1" in run_check(docs_repo).stderr
    )
