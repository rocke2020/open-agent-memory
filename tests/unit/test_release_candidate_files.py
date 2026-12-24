"""Check the release deployment files and private candidate output."""

import os
import runpy
import stat
from contextlib import suppress
from pathlib import Path

import yaml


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
    compose = Path(__file__).parents[2] / "deploy/compose.yaml"
    postgres = yaml.safe_load(compose.read_text())["services"]["postgres"]
    assert postgres.get("command") == ["postgres", "-c", "jit=off"]
