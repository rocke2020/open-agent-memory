"""Exercise the credential-free hook with commits in a linked worktree."""

import shutil
import subprocess
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[2] / "tools"


def git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=repo, check=check, capture_output=True, text=True)


def test_pre_commit_checks_the_linked_worktree_index(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-qb", "main")
    git(repo, "config", "user.name", "Docs")
    git(repo, "config", "user.email", "docs@example.test")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("# Guide\n\nUsage.\n")
    (repo / "README_CN.md").write_text("# 指南\n\n用法。\n")
    (repo / "README_JA.md").write_text("# 使用方法\n\n使い方。\n")
    git(repo, "add", "README.md", "README_CN.md", "README_JA.md")
    git(repo, "commit", "-qm", "Baseline")
    topic = tmp_path / "topic"
    git(repo, "worktree", "add", "-qb", "topic", str(topic))

    hooks = repo / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    shutil.copyfile(TOOLS / "check_docs.py", hooks / "oam-check-docs.py")
    shutil.copy2(TOOLS / "hooks/pre-commit", hooks / "pre-commit")

    good_guide = "# 使用方法\n\n使い方。\n"
    guide = topic / "README_JA.md"
    guide.write_text("# Truncated\n")
    git(topic, "add", "README_JA.md")
    guide.write_text(good_guide)
    baseline = git(topic, "rev-parse", "HEAD").stdout
    rejected = git(topic, "commit", "-qm", "Commit a truncated guide", check=False)
    assert rejected.returncode != 0
    assert "README_JA.md: 1 lines; README.md: 3 lines" in rejected.stderr
    assert git(topic, "rev-parse", "HEAD").stdout == baseline

    guide.write_text("# 使用方法\n\n更新した使い方。\n")
    git(topic, "add", "README_JA.md")
    guide.write_text("# Truncated\n")
    accepted = git(topic, "commit", "-qm", "Update guide")
    assert "3 tracked documents and 2 translations" in accepted.stderr
    assert "更新した使い方。" in git(topic, "show", "HEAD:README_JA.md").stdout
