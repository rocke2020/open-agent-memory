"""Exercise the release gate against isolated Git repositories, without providers."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools/check_release_docs.py"


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def release_repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "release@example.test")
    git(tmp_path, "config", "user.name", "Release test")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.0.1"\n')
    (tmp_path / "README.md").write_text("# Product\nOld usage.\n")
    (tmp_path / "README_CN.md").write_text("# Chinese guide\n")
    (tmp_path / "app.py").write_text("LIMIT = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Initial release")
    git(tmp_path, "tag", "v0.0.1")
    return tmp_path


def run_gate(root, *args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=root,
        capture_output=True,
        text=True,
    )


def bump(root):
    (root / "pyproject.toml").write_text('[project]\nversion = "0.0.2"\n')


def write_notes(root, sections):
    notes = root / "docs/releases/0.0.2.md"
    notes.parent.mkdir(parents=True, exist_ok=True)
    notes.write_text(f"# Open Agent Memory 0.0.2\n\n{sections}\n")


def test_ordinary_code_changes_do_not_require_release_notes(release_repo):
    (release_repo / "app.py").write_text("LIMIT = 2\n")
    result = run_gate(release_repo)
    assert result.returncode == 0, result.stderr
    assert "unchanged" in result.stdout


def test_version_bump_without_release_notes_is_blocked(release_repo):
    bump(release_repo)
    result = run_gate(release_repo)
    assert result.returncode == 1
    assert "docs/releases/0.0.2.md" in result.stderr


def test_release_notes_with_changes_only_pass(release_repo):
    bump(release_repo)
    write_notes(release_repo, "## Changes\n\n- Fix startup errors.")
    (release_repo / "app.py").write_text("LIMIT = 2\n")
    result = run_gate(release_repo)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "sections",
    [
        "## Upgrade\n\nRestart the service.",
        "## Changes\n\n## Upgrade\n\nRestart the service.",
        "## Changes\n\n# Upgrade\n\nRestart the service.",
        "## Changes\n\nTODO: Describe user-visible changes.",
        "## Changes\n\n<!-- Fill in before publishing. -->",
        "```markdown\n## Changes\n\n- Example only.\n```",
        "## Changes\n\n##\tUpgrade\n\nRestart the service.",
    ],
    ids=[
        "missing",
        "empty",
        "top-level-heading",
        "placeholder",
        "comment",
        "fenced-example",
        "tab-heading",
    ],
)
def test_incomplete_release_notes_are_blocked(release_repo, sections):
    bump(release_repo)
    write_notes(release_repo, sections)
    result = run_gate(release_repo)
    assert result.returncode == 1, result.stdout
    assert "## Changes" in result.stderr


def test_missing_base_fails_closed(release_repo):
    bump(release_repo)
    result = run_gate(release_repo, "--base", "v0.0.0")
    assert result.returncode == 1
    assert "Release notes check failed" in result.stderr


def test_unchanged_version_on_pr_does_not_require_notes(release_repo):
    bump(release_repo)
    git(release_repo, "add", ".")
    git(release_repo, "commit", "-qm", "Prepare candidate")
    base = git(release_repo, "rev-parse", "HEAD")
    result = run_gate(release_repo, "--base", base)
    assert result.returncode == 0, result.stderr
    assert "unchanged" in result.stdout


def test_tag_checks_require_a_new_version(release_repo):
    result = run_gate(release_repo, "--base", "v0.0.1", "--require-version-change")
    assert result.returncode == 1
    assert "before the version bump" in result.stderr


@pytest.mark.parametrize("state", ["complete", "missing", "wrong tag"])
def test_default_candidate_check_validates_a_new_product_tag(release_repo, state):
    bump(release_repo)
    if state != "missing":
        write_notes(
            release_repo,
            "## Changes\n\n- Fix startup errors.\n\n## Upgrade\n\nRestart the service.",
        )
    git(release_repo, "add", ".")
    git(release_repo, "commit", "-qm", "Prepare release")
    git(release_repo, "tag", "v0.0.3" if state == "wrong tag" else "v0.0.2")
    result = run_gate(release_repo)
    assert result.returncode == (0 if state == "complete" else 1), result.stderr
    if state == "wrong tag":
        assert "Product tag and project version disagree" in result.stderr
    if state == "missing":
        assert "Missing release notes" in result.stderr
