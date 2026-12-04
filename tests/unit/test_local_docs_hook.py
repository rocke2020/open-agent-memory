"""Exercise the credential-free hook with pushes to an isolated local remote."""

import shutil
import subprocess
from pathlib import Path

HOOK = Path(__file__).resolve().parents[2] / "tools/hooks/pre-push"


def git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=repo, check=check, capture_output=True, text=True)


def test_main_push_checks_the_commit_without_dotenv(tmp_path):
    repo = tmp_path / "repo"
    remote = tmp_path / "remote.git"
    repo.mkdir()
    git(repo, "init", "-qb", "main")
    git(repo, "config", "user.name", "Docs")
    git(repo, "config", "user.email", "docs@example.test")
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "test", str(remote))
    (repo / "README.md").write_text("# Guide\n\nUsage.\n")
    (repo / "README_CN.md").write_text("# 指南\n\n用法。\n")
    (repo / "README_JA.md").write_text("# 使用方法\n\n使い方。\n")
    git(repo, "add", "README.md", "README_CN.md", "README_JA.md")
    git(repo, "commit", "-qm", "Baseline")
    git(repo, "push", "test", "HEAD:main")
    (repo / "tools").mkdir()
    for name in ("check_docs.py", "check_release_docs.py"):
        shutil.copyfile(HOOK.parent.parent / name, repo / "tools" / name)
    hook = repo / ".git/hooks/pre-push"
    shutil.copyfile(HOOK, hook)
    hook.chmod(0o755)

    guide = repo / "README_JA.md"
    (repo / "README.md").write_text("# Guide\n\nUpdated usage.\n")
    git(repo, "commit", "-qam", "Update English guide")
    guide.write_text("# Broken in the worktree\n")
    accepted = git(repo, "push", "test", "HEAD:main", check=False)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "3 tracked documents and 2 translations" in accepted.stdout
    passing_tip = git(repo, "rev-parse", "HEAD").stdout

    git(repo, "commit", "-qam", "Commit a truncated guide")
    guide.write_text("# 使用方法\n\n使い方。\n")
    rejected = git(repo, "push", "test", "HEAD:main", check=False)
    assert rejected.returncode != 0
    assert "README_JA.md: 1 lines; README.md: 3 lines" in rejected.stderr
    assert git(remote, "rev-parse", "refs/heads/main").stdout == passing_tip
    assert git(repo, "push", "test", "HEAD:topic").stdout == ""
