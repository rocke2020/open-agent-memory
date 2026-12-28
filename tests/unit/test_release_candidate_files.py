"""Check the release deployment files and private candidate output."""

import json
import os
import re
import runpy
import stat
from contextlib import suppress
from pathlib import Path
from urllib.parse import urljoin

import pytest
import yaml


@pytest.mark.parametrize("plugin", ["dsh", "openclaw"])
def test_npm_chinese_link_targets_latest_published_manual(plugin):
    root = Path(__file__).parents[2] / "integrations" / plugin
    package = json.loads((root / "package.json").read_text())
    link = re.search(r"\[简体中文\]\(([^)]+)\)", (root / "README.md").read_text())
    assert link
    name = package["name"]
    target = urljoin(f"https://www.npmjs.com/package/{name}", link[1])
    # The repository advertises the next plugin version before npm publishes it.
    assert target == f"https://cdn.jsdelivr.net/npm/{name}@latest/README_CN.md"
    assert "README_CN.md" in package["files"]
    chinese = (root / "README_CN.md").read_text()
    assert "## 验证" in chinese
    # Host detail panels can render relative Markdown links as plain text.
    english = re.search(r"\[English\]\(([^)]+)\)", chinese)
    assert english
    assert english[1] == (
        f"https://github.com/rocke2020/open-agent-memory/blob/main/integrations/{plugin}/README.md"
    )
    if plugin == "dsh":
        assert "locale/zh.json" in package["files"]
        locale = json.loads((root / "locale/zh.json").read_text())
        assert locale["meta"]["detail"] == "README_CN.md"


def test_private_candidate_save_never_relies_on_post_write_chmod(tmp_path, monkeypatch):
    save = runpy.run_path(str(Path(__file__).parents[1] / "release/verify_candidate.py"))["save"]

    def denied_chmod(*args, **kwargs):
        raise OSError("simulated interruption before permission change")

    monkeypatch.setattr(Path, "chmod", denied_chmod)
    previous = os.umask(0o022)
    try:
        with suppress(OSError):
            save(tmp_path / "user.private.json", {"key": "synthetic-only"}, private=True)
        written = [path for path in tmp_path.iterdir() if "synthetic-only" in path.read_text()]
        assert written
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in written)
    finally:
        os.umask(previous)


def test_compose_disables_postgres_jit_by_default():
    compose = Path(__file__).parents[2] / "deploy/docker/compose.yaml"
    postgres = yaml.safe_load(compose.read_text())["services"]["postgres"]
    assert postgres.get("command") == ["postgres", "-c", "jit=off"]
