"""Exercise the packaged Kubernetes resources with Helm 3 when available."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from oam.config import load_config

CHART = Path(__file__).parents[2] / "deploy" / "helm"
EXAMPLE = CHART / "values-example.yaml"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="requires Helm")


def render(*options):
    return subprocess.run(
        ["helm", "template", "demo", str(CHART), "--namespace", "oam", *options],
        capture_output=True,
        text=True,
    )


def resources(*options):
    result = render(*options)
    assert result.returncode == 0, result.stderr
    return list(yaml.safe_load_all(result.stdout))


def secret_names(container):
    return {
        entry["valueFrom"]["secretKeyRef"]["name"]
        for entry in container["env"]
        if "valueFrom" in entry
    } | {ref["secretRef"]["name"] for ref in container.get("envFrom", [])}


def test_external_migration_remains_the_default():
    docs = resources()
    assert all("helm.sh/hook" not in d["metadata"].get("annotations", {}) for d in docs)
    assert not any(d["kind"] == "Job" for d in docs)
    manual = ["-f", str(EXAMPLE), "--set", "migration.hooks=false"]
    assert not any(d["kind"] == "Job" for d in resources(*manual))
    config, job = resources(
        *manual,
        "--set-string",
        "migration.jobName=upgrade-one",
        "--show-only",
        "templates/migration.yaml",
    )
    assert job["metadata"]["name"] == "upgrade-one"
    assert config["metadata"]["name"] == "upgrade-one-config"
    assert "annotations" not in job["metadata"]


@pytest.mark.parametrize("inspector", [False, True])
def test_helm_migrates_before_workloads_without_sharing_the_migration_login(tmp_path, inspector):
    args = ["-f", str(EXAMPLE), "--set-string", "api.forwardedAllowIPs=10.0.0.2"]
    if inspector:
        args.extend(["--set-string", "secrets.inspector=web"])
    docs = resources(*args)
    (job,) = [doc for doc in docs if doc["kind"] == "Job"]
    pod = job["spec"]["template"]["spec"]
    assert pod["containers"][0]["args"] == ["migrate"]
    assert secret_names(pod["containers"][0]) == (
        {"oam-migration", "web"} if inspector else {"oam-migration"}
    )
    name = next(v["configMap"]["name"] for v in pod["volumes"] if v["name"] == "config")
    maps = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ConfigMap"}
    assert name != "demo-config"
    assert maps[name]["data"] == maps["demo-config"]["data"]
    config = tmp_path / "operator.yaml"
    config.write_text(maps[name]["data"]["operator.yaml"])
    resolved = load_config(config, environment={}).config
    assert not resolved.database.migrate_on_startup and not resolved.database.require_rls
    assert resolved.resource.library_modalities == ("text",)
    assert resolved.auth.mode == ("standalone" if inspector else "api_key")
    annotations = [d["metadata"]["annotations"] for d in (maps[name], job)]
    for meta in annotations:
        assert set(meta["helm.sh/hook"].split(",")) == {"pre-install", "pre-upgrade"}
        assert meta["helm.sh/hook-delete-policy"] == "hook-succeeded"
    assert int(annotations[0]["helm.sh/hook-weight"]) < int(annotations[1]["helm.sh/hook-weight"])
    deployments = [d for d in docs if d["kind"] == "Deployment"]
    assert len(deployments) == 2
    for deployment in deployments:
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        is_api = container["name"] == "api"
        assert "oam-migration" not in secret_names(container)
        assert ("web" in secret_names(container)) == (is_api and inspector)
        forwarded = [e["value"] for e in container["env"] if e["name"] == "FORWARDED_ALLOW_IPS"]
        assert forwarded == (["10.0.0.2"] if is_api else [])


@pytest.mark.parametrize(
    "setting", ["migration.jobName=manual", "oamConfig.database.migrate_on_startup=true"]
)
def test_helm_rejects_conflicting_migration_owners(setting):
    result = render("--set", "migration.hooks=true", "--set", setting)
    assert result.returncode != 0
    assert "migration.hooks" in result.stderr
