import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import oam.cli as cli
from oam.cli import _preflight, main
from oam.config import load_config
from oam.models.preflight import (
    ChatProbeOutput,
    EmbeddingProbeOutput,
    VisionProbeOutput,
)

REPOSITORY_ROOT = Path(__file__).parents[2]


@pytest.fixture(autouse=True)
def unconfigured_model_environment(monkeypatch):
    models = load_config(REPOSITORY_ROOT / "configs/oam.yaml").config.models
    for binding in (models.vlm, models.embedding, models.reranker, models.decision):
        if binding is None:
            continue
        for name in (binding.model_env, binding.endpoint_env, binding.api_key_env):
            if name is not None:
                monkeypatch.delenv(name, raising=False)


def test_cli_entrypoint_loads_dotenv_without_overriding_process_environment(
    tmp_path, monkeypatch, capsys
) -> None:
    dotenv_config = tmp_path / "dotenv.yaml"
    dotenv_config.write_text("resource:\n  max_bytes: 12345\n", encoding="utf-8")
    system_config = tmp_path / "system.yaml"
    system_config.write_text("resource:\n  max_bytes: 54321\n", encoding="utf-8")
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text(
        f"OAM_CONFIG={dotenv_config}\nOAM_DOTENV_ONLY=loaded\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OAM_CONFIG", str(system_config))
    monkeypatch.delenv("OAM_DOTENV_ONLY", raising=False)

    exit_code = cli.entrypoint(["preflight", "--json"], dotenv_path=dotenv_path)

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["config_sha256"] == load_config(system_config).sha256
    assert cli.os.environ["OAM_DOTENV_ONLY"] == "loaded"


def test_version_command_reports_installed_package_metadata(tmp_path) -> None:
    metadata = tmp_path / "open_agent_memory-9.8.7.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: open-agent-memory\nVersion: 9.8.7\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from oam.cli import main; raise SystemExit(main(['--version']))",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join((str(tmp_path), str(REPOSITORY_ROOT / "src"))),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "open-agent-memory 9.8.7"


def test_validate_export_command_checks_downloaded_members(tmp_path, capsys) -> None:
    import hashlib

    manifest = {
        "format_version": 1,
        "counts": {},
        "records_sha256": hashlib.sha256(b"").hexdigest(),
        "parts": [],
        "originals": [],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert main(["validate-export", str(tmp_path)]) == 0
    assert "valid export" in capsys.readouterr().out

    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    assert main(["validate-export", str(tmp_path)]) == 2


@pytest.mark.parametrize("enable_features", [False, True], ids=["disabled", "enabled"])
def test_preflight_fails_closed_and_names_every_missing_required_role(
    tmp_path, capsys, enable_features
) -> None:
    config = tmp_path / "unbound.yaml"
    config.write_text(
        "index:\n  insights_enabled: " + str(enable_features).lower() + "\n"
        "profile:\n  enabled: " + str(enable_features).lower() + "\n"
        "models:\n  embedding: null\n  reasoning_effort:\n"
        + "".join(
            f"    {role}: null\n" for role in ("abstract", "extraction", "insights", "profile")
        )
    )
    exit_code = _preflight(config, as_json=True, environment={})

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert {key: value for key, value in payload.items() if key != "roles"} == {
        "config_sha256": payload["config_sha256"],
        "contract_version": "0.0.1",
        "missing_required_roles": [
            "abstract",
            "embedding",
            "extraction",
        ]
        + (["insights", "profile"] if enable_features else []),
        "ready": False,
    }
    assert {role["status"] for role in payload["roles"]} == {"disabled"}
    assert len(payload["config_sha256"]) == 64


def test_command_help_exposes_required_step_two_entrypoints(capsys) -> None:
    exit_code = main(["--help"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert all(
        command in output
        for command in ["preflight", "migrate", "api", "worker", "recover-bootstrap"]
    )


def test_api_command_uses_memory_ui_default_port(monkeypatch) -> None:
    import uvicorn

    launched = {}
    monkeypatch.delenv("OAM_API_DSN", raising=False)
    monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)

    def capture_run(app, *, host, port):
        assert app.title == "Open Agent Memory"
        launched.update(host=host, port=port)

    monkeypatch.setattr(uvicorn, "run", capture_run)
    monkeypatch.setattr(cli, "validate_startup_environment", lambda *args, **kwargs: None)

    assert main(["api", "--config", str(REPOSITORY_ROOT / "configs" / "oam.yaml")]) == 0
    assert launched == {"host": "127.0.0.1", "port": 17333}


class PassingProbeClient:
    def __init__(self) -> None:
        self.roles_probed = 0

    def probe_chat(self, binding, *, max_output_tokens):
        self.roles_probed += 1
        return ChatProbeOutput(content='{"ok": true}', finish_reason="stop")

    def probe_embeddings(self, binding, texts):
        self.roles_probed += 1
        return EmbeddingProbeOutput(vectors=((0.1, 0.2), (0.2, 0.3)))

    def probe_image_embeddings(self, binding):
        self.roles_probed += 1
        return EmbeddingProbeOutput(vectors=((0.1, 0.2),))

    def probe_vision(self, binding, *, max_output_tokens):
        self.roles_probed += 1
        return VisionProbeOutput(
            content='{"left":"red","right":"blue"}',
            finish_reason="stop",
        )

    def probe_rerank(self, binding, documents):
        raise AssertionError("the optional reranker is not configured")


@pytest.mark.parametrize("images", [False, True])
def test_preflight_resolves_vlm_and_probes_selected_embedding_modalities(
    tmp_path, capsys, monkeypatch, images
) -> None:
    config_path = tmp_path / "oam.yaml"
    config_path.write_text(
        f"""
models:
  reasoning_effort:
    extraction: none
    insights: none
    abstract: none
    profile: none
  vlm:
    protocol: openai_chat
    model: synthetic-model
    model_env: null
    endpoint_env: SYNTHETIC_MODEL_URL
    api_key_env: null
  embedding:
    protocol: openai_compatible
    model: synthetic-model
    model_env: null
    endpoint_env: SYNTHETIC_MODEL_URL
    api_key_env: null
    capabilities: [embeddings{", image_embeddings" if images else ""}]
""",
        encoding="utf-8",
    )
    client = PassingProbeClient()
    monkeypatch.setenv("OAM_LIBRARY_MODALITIES", "text,image" if images else "text")

    exit_code = _preflight(
        config_path,
        as_json=True,
        environment={
            "SYNTHETIC_MODEL_URL": "https://models.example.test/v1",
            "OAM_LIBRARY_MODALITIES": "text" if images else "text,image",
        },
        probe_client=client,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["ready"] is True
    assert payload["missing_required_roles"] == []
    assert {role["status"] for role in payload["roles"]} == {"passed", "disabled"}
    assert client.roles_probed == (2 if images else 1)
    extraction = next(role for role in payload["roles"] if role["role"] == "extraction")
    assert extraction["status"] == "passed"
    assert extraction["detail"] == "binding resolved"


def test_environment_may_select_one_alternate_config_path(tmp_path, monkeypatch, capsys) -> None:
    config_path = tmp_path / "alternate.yaml"
    config_path.write_text("resource:\n  max_bytes: 12345\n", encoding="utf-8")
    monkeypatch.setenv("OAM_CONFIG", str(config_path))

    exit_code = main(["preflight", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["config_sha256"] == load_config(config_path).sha256
