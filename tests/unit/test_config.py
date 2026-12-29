import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from oam.config import ConfigurationError, ModelCapability, load_config
from oam.models.embedding_text import query_prefix

REPOSITORY_ROOT = Path(__file__).parents[2]


def test_retired_resource_indexing_mode_is_rejected_in_operator_yaml(tmp_path):
    override = tmp_path / "operator.yaml"
    override.write_text("resource: {indexing_mode: default}\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match=r"resource\.indexing_mode"):
        load_config(override)


def test_standalone_embedding_config_enables_image_indexing():
    config = load_config(REPOSITORY_ROOT / "deploy" / "standalone" / "embedding.yaml").config

    assert config.resource_page_embeddings_enabled is True
    assert config.resource.library_modalities == ("text", "image")


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("embeddinggemma-2-onnx-q4", "task: search result | query: "),
        ("kinfra-vl-embedding-2b", ""),
    ],
)
def test_standalone_query_prefix_follows_selected_model(model, expected):
    env = {"OAM_EMBEDDING_MODEL": model}
    path = REPOSITORY_ROOT / "deploy" / "standalone" / "embedding.yaml"
    assert query_prefix(load_config(path, environment=env).config, env) == expected


def test_native_kubernetes_api_and_worker_resolve_the_shared_environment():
    manifests = REPOSITORY_ROOT / "deploy" / "k8s"
    config_map, api, _ = yaml.safe_load_all((manifests / "api.yaml").read_text())
    worker = yaml.safe_load((manifests / "worker.yaml").read_text())
    operator = REPOSITORY_ROOT / "deploy" / "docker" / "runtime.yaml"

    assert config_map["data"]["OAM_DATABASE_REQUIRE_RLS"] == "false"
    for deployment in (api, worker):
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        assert {"configMapRef": {"name": config_map["metadata"]["name"]}} in container["envFrom"]
        config = load_config(operator, environment=config_map["data"]).config
        assert config.database.migrate_on_startup
        assert not config.database.require_rls
        assert config.auth.mode == "standalone"
        assert not config.worker.embedded_enabled
        assert config.index.embedding_dimensions == 2048
        assert config.models.embedding and config.models.embedding.protocol == "kinfra_multimodal"
        assert config.resource_page_embeddings_enabled


def test_compose_worker_has_time_to_drain_before_docker_stops_it():
    docker = REPOSITORY_ROOT / "deploy" / "docker"
    worker = yaml.safe_load((docker / "compose.yaml").read_text())["services"]["worker"]
    config = load_config(docker / "runtime.yaml", environment={}).config

    assert int(worker["stop_grace_period"].removesuffix("s")) > config.lease.shutdown_seconds


def test_deployment_environment_overrides_operator_yaml(tmp_path):
    operator = tmp_path / "operator.yaml"
    operator.write_text(
        "auth: {mode: api_key}\n"
        "database: {migrate_on_startup: false, require_rls: false}\n"
        "worker: {embedded_enabled: true}\n"
        "index: {embedding_dimensions: 1024}\n"
        "models: {embedding: {protocol: openai_compatible, capabilities: [embeddings]}}\n"
        "resource: {library_modalities: [text, image], max_bytes: 12345}\n"
    )
    environment = {
        "OAM_AUTH_MODE": "standalone",
        "OAM_DATABASE_MIGRATE_ON_STARTUP": "true",
        "OAM_DATABASE_REQUIRE_RLS": "true",
        "OAM_WORKER_EMBEDDED_ENABLED": "false",
        "OAM_EMBEDDING_DIMENSIONS": "2048",
        "OAM_EMBEDDING_PROTOCOL": "kinfra_multimodal",
        "OAM_EMBEDDING_CAPABILITIES": "embeddings, image_embeddings",
        "OAM_LIBRARY_MODALITIES": "text",
    }

    resolved = load_config(operator, environment=environment)
    config = resolved.config

    assert config.auth.mode == "standalone"
    assert config.database.migrate_on_startup and config.database.require_rls
    assert not config.worker.embedded_enabled
    assert config.index.embedding_dimensions == 2048
    assert config.models.embedding and config.models.embedding.protocol == "kinfra_multimodal"
    assert config.resource_page_embeddings_enabled
    assert config.resource.library_modalities == ("text",)
    assert config.resource.max_bytes == 12345
    assert resolved.sha256 != load_config(operator, environment={}).sha256
    assert load_config(operator, environment=dict.fromkeys(environment, " ")) == load_config(
        operator, environment={}
    )


@pytest.mark.parametrize(
    ("name", "value", "error"),
    [
        ("OAM_DATABASE_REQUIRE_RLS", "typo", r"database\.require_rls"),
        ("OAM_AUTH_MODE", "none", r"auth\.mode"),
        ("OAM_EMBEDDING_DIMENSIONS", "0", r"index\.embedding_dimensions"),
        ("OAM_EMBEDDING_PROTOCOL", "openai_chat", r"models\.embedding\.protocol"),
        ("OAM_EMBEDDING_CAPABILITIES", "image_embeddings", "requires capability 'embeddings'"),
    ],
)
def test_invalid_deployment_environment_fails_config_validation(name, value, error):
    with pytest.raises(ConfigurationError, match=error):
        load_config(REPOSITORY_ROOT / "configs" / "oam.yaml", environment={name: value})


@pytest.mark.parametrize(
    ("modalities", "image_configured", "images_enabled"),
    [("text", True, False), (" TEXT, image ", False, True), ("", True, True)],
)
def test_library_modalities_override_only_upload_policy(
    monkeypatch, tmp_path, modalities, image_configured, images_enabled
):
    path = tmp_path / "operator.yaml"
    capabilities = ["embeddings", "image_embeddings"] if image_configured else ["embeddings"]
    path.write_text(
        yaml.safe_dump(
            {
                "resource": {
                    "library_modalities": ["text", "image"] if image_configured else ["text"]
                },
                "models": {"embedding": {"capabilities": capabilities}},
            }
        )
    )
    monkeypatch.delenv("OAM_LIBRARY_MODALITIES", raising=False)
    original = load_config(path)
    monkeypatch.setenv("OAM_LIBRARY_MODALITIES", modalities)

    resolved = load_config(path)

    assert resolved.config.resource_page_embeddings_enabled is image_configured
    assert resolved.config.resource.library_modalities == (
        ("text", "image") if images_enabled else ("text",)
    )
    embedding = resolved.config.models.embedding
    assert embedding is not None
    assert (ModelCapability.IMAGE_EMBEDDINGS in embedding.capabilities) is image_configured
    assert (resolved.sha256 != original.sha256) is (images_enabled != image_configured)


@pytest.mark.parametrize("modalities", ["image", "text,video", "text,,image", "text,text"])
def test_library_modalities_rejects_unsupported_values(monkeypatch, modalities):
    monkeypatch.setenv("OAM_LIBRARY_MODALITIES", modalities)

    with pytest.raises(ConfigurationError, match="OAM_LIBRARY_MODALITIES"):
        load_config(REPOSITORY_ROOT / "configs" / "oam.yaml")


def test_legacy_text_only_helm_values_keep_upload_policy_independent(tmp_path, monkeypatch):
    operator = tmp_path / "operator.yaml"
    operator.write_text("resource: {enable_img_embedding: false}")
    monkeypatch.setattr("oam.config.paths.default_config_path", lambda: operator)
    config = load_config(operator, environment={}).config
    assert not config.resource_page_embeddings_enabled
    assert config.resource.library_modalities == ("text", "image")

    selected = tmp_path / "selected.yaml"
    binding = "models: {embedding: {capabilities: [embeddings, image_embeddings]}}"
    selected.write_text(binding)
    with pytest.raises(ConfigurationError, match="image_embeddings"):
        load_config(selected)

    selected.write_text(binding + "\nresource: {index_page_embeddings: true}")
    resolved = load_config(selected)
    assert resolved.config.resource_page_embeddings_enabled
    operator.write_text("{}")
    selected.write_text(binding)
    assert load_config(selected).sha256 == resolved.sha256


@pytest.mark.parametrize("value", ["null", "0", "'false'"])
def test_legacy_image_switch_requires_a_boolean(tmp_path, value):
    path = tmp_path / "operator.yaml"
    path.write_text(f"resource: {{enable_img_embedding: {value}}}")
    with pytest.raises(ConfigurationError, match="enable_img_embedding"):
        load_config(path)


@pytest.mark.parametrize("key", ["index_page_embeddings", "enable_img_embedding"])
def test_retired_image_switch_cannot_silently_enable_pixels(tmp_path, key):
    path = tmp_path / "config.yaml"
    binding = "models: {embedding: {capabilities: [embeddings, image_embeddings]}}"
    path.write_text(f"resource: {{{key}: false}}\n{binding}")
    with pytest.raises(ConfigurationError, match="image_embeddings"):
        load_config(path)

    path.write_text(f"resource: {{{key}: true, pdf_layout_embeddings: true}}\n{binding}")
    config = load_config(path).config
    assert config.resource_page_embeddings_enabled
    assert config.resource.pdf_layout_text_grouping
    assert key not in config.resource.model_dump()


@pytest.mark.parametrize("invalid", ["mid", "unknown", None])
def test_invalid_default_recall_level_is_rejected(tmp_path, invalid):
    path = tmp_path / "override.yaml"
    path.write_text(yaml.safe_dump({"search": {"default_recall_level": invalid}}))
    with pytest.raises(ConfigurationError, match=r"search\.default_recall_level"):
        load_config(path)


@pytest.mark.parametrize(
    "mode,other,unchanged",
    [("fast", "normal", 200), ("normal", "deep", 200), ("deep", "fast", 64)],
)
def test_temporal_traversal_budget_override_is_independent_per_mode(
    tmp_path, mode, other, unchanged
):
    path = tmp_path / "override.yaml"
    path.write_text(yaml.safe_dump({"search": {mode: {"temporal_nodes": 150}}}))

    search = load_config(path).config.search

    assert getattr(search, mode).temporal_nodes == 150
    assert getattr(search, other).temporal_nodes == unchanged


@pytest.mark.parametrize("mode", ["fast", "normal", "deep"])
@pytest.mark.parametrize("invalid", [0, -1, 1.5])
def test_temporal_traversal_budget_rejects_invalid_values(tmp_path, mode, invalid):
    path = tmp_path / "override.yaml"
    path.write_text(yaml.safe_dump({"search": {mode: {"temporal_nodes": invalid}}}))
    with pytest.raises(ConfigurationError):
        load_config(path)


def test_removed_shared_temporal_budget_is_rejected(tmp_path):
    path = tmp_path / "override.yaml"
    path.write_text(yaml.safe_dump({"search": {"temporal_nodes": 300}}))
    with pytest.raises(ConfigurationError, match="search.temporal_nodes"):
        load_config(path)


@pytest.mark.parametrize("mode", ["fast", "normal"])
@pytest.mark.parametrize(
    "key,value",
    [
        ("lexical_ranking", "per_term"),
        ("partial_match_gate", "off"),
        ("adjacent_user_context", False),
        ("adjacent_user_context_max_chars", 1000),
        ("causal_graph", False),
        ("fact_source_bodies", "required"),
    ],
)
def test_legacy_preset_search_setting_requires_moving_to_shared_key(tmp_path, mode, key, value):
    path = tmp_path / "override.yaml"
    path.write_text(yaml.safe_dump({"search": {mode: {key: value}}}))
    with pytest.raises(ConfigurationError, match=rf"search\.{mode}\.{key}"):
        load_config(path)


@pytest.mark.parametrize("invalid", [0, -1, True, 1.5])
def test_adjacent_context_character_cap_rejects_invalid_values(tmp_path, invalid):
    path = tmp_path / "override.yaml"
    path.write_text(yaml.safe_dump({"search": {"adjacent_user_context_max_chars": invalid}}))
    with pytest.raises(ConfigurationError, match=r"search\.adjacent_user_context_max_chars"):
        load_config(path)


def test_index_causal_extraction_switch_is_owned_by_canonical_yaml():
    from oam.config import IndexConfig

    values = yaml.safe_load((REPOSITORY_ROOT / "configs/defaults.yaml").read_text())["index"]
    disabled = IndexConfig.model_validate(values)
    enabled = IndexConfig.model_validate({**values, "enable_causal_graph": True})
    assert disabled.enable_causal_graph is False
    assert enabled.enable_causal_graph is True


@pytest.mark.parametrize("mode", ["fast", "normal"])
def test_recall_causal_switch_is_independent_of_entity_graph_mode(mode, tmp_path):
    path = tmp_path / "causal.yaml"
    path.write_text(f'search:\n  causal_graph: true\n  {mode}:\n    entity_semantic_graph: "off"\n')
    search = load_config(path).config.search
    assert search.causal_graph is True
    assert getattr(search, mode).entity_semantic_graph == "off"


def test_fts_rank_weights_reject_values_outside_postgres_range() -> None:
    from pydantic import ValidationError

    from oam.config import SearchConfig

    search = load_config(REPOSITORY_ROOT / "configs" / "oam.yaml").config.search
    for invalid in (-0.1, 1.01, float("inf"), float("nan")):
        values = search.model_dump()
        values["fts_rank_weights"] = [invalid, *values["fts_rank_weights"][1:]]
        with pytest.raises(ValidationError):
            SearchConfig.model_validate(values)


def test_canonical_config_freezes_v001_trial_limits_and_model_role_bindings() -> None:
    resolved = load_config(REPOSITORY_ROOT / "configs" / "oam.yaml")

    assert resolved.config.contract_version == "0.0.1"
    assert resolved.config.resource.max_bytes == 100 * 1024 * 1024
    assert resolved.config.resource.max_pdf_pages == 100
    assert resolved.config.resource.max_images == 20
    assert resolved.config.resource.max_pixels_per_image == 40_000_000
    assert resolved.config.resource.max_input_pixels_per_image == 100_000_000
    assert resolved.config.resource.max_total_pixels == 250_000_000
    assert resolved.config.api.max_request_bytes == 128 * 1024 * 1024
    assert resolved.config.user.max_reports == 100
    assert resolved.config.user.max_chats == 1_000
    assert resolved.config.api.max_concurrent_requests == 10
    assert resolved.config.models.vlm is not None
    assert resolved.config.models.embedding is not None
    assert resolved.config.models.vlm.model_env == "VLM_MODEL"
    assert resolved.config.models.vlm.endpoint_env == "VLM_BASE_URL"
    assert resolved.config.models.vlm.api_key_env == "VLM_API_KEY"
    assert resolved.config.models.embedding.model_env == "OAM_EMBEDDING_MODEL"
    assert "thinking" not in resolved.config.models.model_dump()["vlm"]
    assert resolved.config.models.required_unbound_roles() == set()
    assert len(resolved.sha256) == 64


@pytest.mark.parametrize("legacy_fields", [{}, {"capabilities": ["text"]}])
def test_vlm_always_resolves_text_and_vision(legacy_fields) -> None:
    from oam.config import ModelsConfig
    from oam.models.bindings import resolve_model_binding

    models = ModelsConfig.model_validate(
        {
            "reasoning_effort": {"extraction": "low"},
            "vlm": {
                "protocol": "openai_chat",
                "model": "synthetic-vlm",
                "endpoint_env": "MODEL_URL",
                **legacy_fields,
            },
        }
    )

    binding = resolve_model_binding(models, "extraction", {"MODEL_URL": "https://model.example/v1"})
    assert binding is not None
    assert binding.capabilities == {"text", "vision"}


def test_role_binding_requires_the_capability_consumed_by_the_role(tmp_path: Path) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text(
        """
models:
  embedding:
      protocol: openai_compatible
      model: example-chat
      model_env: null
      endpoint_env: OAM_SHARED_URL
      api_key_env: OAM_SHARED_KEY
      capabilities: [text]
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="embedding.*embeddings"):
        load_config(path)


def test_optional_reranker_and_planner_may_be_unbound(tmp_path: Path) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text("{}\n", encoding="utf-8")

    resolved = load_config(path)

    assert resolved.config.models.reranker is None
    assert resolved.config.models.reasoning_effort.planner is None


@pytest.mark.parametrize("protocol", ["openai_compatible", "dashscope_rerank"])
def test_resource_text_image_reranker_mode_requires_dashscope(
    tmp_path: Path, protocol: str
) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text(
        "\n".join(
            (
                "resource:",
                "  page_reranker_mode: text_image",
                "models:",
                "  reranker:",
                f"    protocol: {protocol}",
                "    model: test-reranker",
                "    endpoint_env: RERANK_URL",
                "",
            )
        ),
        encoding="utf-8",
    )

    if protocol == "dashscope_rerank":
        config = load_config(path).config
        assert config.resource.page_reranker_mode == "text_image"
        assert config.models.reranker is not None
        assert config.models.reranker.capabilities == {"rerank"}
    else:
        with pytest.raises(ConfigurationError, match="text_image requires a DashScope reranker"):
            load_config(path)


def test_resource_text_image_reranker_mode_requires_a_reranker_binding(tmp_path: Path) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text("resource:\n  page_reranker_mode: text_image\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="text_image requires a DashScope reranker"):
        load_config(path)


@pytest.mark.parametrize("mode", ["api_key", "standalone"])
def test_operator_selects_auth_mode(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text(f"auth:\n  mode: {mode}\n", encoding="utf-8")

    assert load_config(path).config.auth.mode == mode


@pytest.mark.parametrize(
    "mode", ["dev", "trusted", "none", "shared_key", "oidc", "ldap", "unknown"]
)
def test_unsupported_auth_modes_fail_configuration(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text(f"auth:\n  mode: {mode}\n", encoding="utf-8")

    with pytest.raises(ConfigurationError):
        load_config(path)


def test_unknown_configuration_keys_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text("models:\n  provider: hidden-default\n", encoding="utf-8")

    with pytest.raises(ConfigurationError):
        load_config(path)


def test_canonical_config_has_one_owner_for_database_auth_and_work_limits() -> None:
    config = load_config(REPOSITORY_ROOT / "configs" / "oam.yaml").config

    assert config.database.migrate_on_startup is False
    assert config.database.migration_dsn_env == "OAM_MIGRATION_DSN"
    assert config.database.api_dsn_env == "OAM_API_DSN"
    assert config.database.worker_queue_dsn_env == "OAM_WORKER_QUEUE_DSN"
    assert config.database.worker_content_dsn_env == "OAM_WORKER_CONTENT_DSN"
    assert config.database.api_pool_max == 10
    assert config.database.worker_pool_max == 10
    assert config.database.pool_min_size == 1
    assert config.database.indexing_concurrency == 4
    assert config.auth.cache_ttl_seconds == 30
    assert config.auth.cache_max_entries == 4096
    assert config.ingest.max_bytes == 128 * 1024
    assert config.ingest.max_messages == 128
    assert config.queue.max_pending_per_user == 1000
    assert config.provider.llm_concurrency == 32
    assert config.provider.embedding_concurrency == 8
    assert config.provider.embedding_search_reserved == 0
    assert config.user.concurrency == 2


def test_canonical_config_freezes_every_shared_runtime_limit() -> None:
    config = load_config(REPOSITORY_ROOT / "configs" / "oam.yaml").config

    assert (
        config.chunk.ingestion.target_estimated_tokens,
        config.chunk.ingestion.max_estimated_tokens,
    ) == (
        2048,
        4096,
    )
    assert config.chunk.ingestion.extractable_overlap_estimated_tokens == 0
    assert config.chunk.ingestion.previous_context_estimated_tokens == 128
    assert config.extraction.max_input_tokens == 8192
    assert config.extraction.max_output_tokens is None
    assert config.index.insight_max_output_tokens is None
    assert config.resource.max_output_tokens is None
    assert config.extraction.group_max_estimated_output_tokens == 4096
    assert config.extraction.max_facts_per_group == 64
    index_limits = (
        config.index.semantic_link_min_similarity,
        config.index.semantic_link_max_neighbors,
    )
    assert index_limits == (
        0.7,
        20,
    )
    assert config.search.normal_arm_weights.model_dump() == {
        "lexical": 1.0,
        "dense": 1.0,
        "graph": 0.1,
        "temporal": 1.0,
    }
    assert config.search.graph_seed_min_similarity == 0.3
    assert config.search.graph_seed_max == 12
    assert config.search.normal.source_seed_results == 36
    assert config.search.relation_hops == 2
    assert config.search.relation_candidates == 32
    assert config.search.entity_candidates_per_entity == 200
    assert config.search.ann_iterative_scan == "strict_order"
    assert config.search.ann_scan_max_tuples == 20_000
    assert [
        (
            tier.context_max_tokens,
            tier.channel_candidates,
            tier.fused_candidates,
            tier.temporal_nodes,
            tier.source_seed_results,
            tier.max_results,
        )
        for tier in (config.search.fast, config.search.normal, config.search.deep)
    ] == [
        (8000, 64, 128, 64, 36, 88),
        (12000, 96, 128, 200, 36, 128),
        (16000, 96, 154, 200, 36, 154),
    ]
    assert "context" not in type(config).model_fields
    assert "recall" not in type(config.chunk).model_fields
    assert config.profile.max_response_tokens == 18000
    assert config.profile.max_content_bytes == 16384
    assert config.profile.max_input_tokens == 1000000
    assert config.profile.max_output_tokens == 4096
    assert config.profile.attempt_timeout_seconds == 180
    assert (config.planner.max_calls, config.planner.max_context_tokens) == (1, 2048)
    assert config.request.batch_deadline_seconds == 10
    assert config.request.delegated_deadline_seconds == 10
    assert config.model.attempt_timeout_seconds == 600
    assert config.retry.max_attempts == 4
    assert (
        config.lease.seconds,
        config.lease.heartbeat_seconds,
        config.lease.shutdown_seconds,
    ) == (90, 20, 90)
    assert (config.trace.content_retention_days, config.trace.metadata_retention_days) == (7, 30)
    assert config.evidence.default_retention_days == 365
    assert config.audit.retention_days == 90
    assert config.export.retention_hours == 24
    assert config.backup.retention_days == 30


def test_config_identity_is_stable_across_fresh_process_hash_seeds(tmp_path: Path) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text(
        """
models:
  vlm:
      protocol: openai_chat
      model: example-model
      model_env: null
      endpoint_env: OAM_SHARED_URL
      capabilities: [vision, text]
""",
        encoding="utf-8",
    )
    command = [
        sys.executable,
        "-c",
        "from oam.config import load_config; import sys; print(load_config(sys.argv[1]).sha256)",
        str(path),
    ]

    identities = {
        subprocess.check_output(
            command,
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            text=True,
        ).strip()
        for seed in (1, 2, 3)
    }

    assert len(identities) == 1


def test_partial_config_inherits_canonical_yaml_in_a_fresh_process(tmp_path: Path) -> None:
    config_directory = tmp_path / "configs"
    config_directory.mkdir()
    (config_directory / "oam.yaml").write_text(
        "resource:\n  max_bytes: 12345\n"
        "chunk:\n  ingestion:\n    target_estimated_tokens: 37\n"
        "search:\n  normal:\n    context_max_tokens: 101\n"
        "index:\n  insight_consolidation_delay_hours: 48\n"
    )
    override = tmp_path / "operator.yaml"
    override.write_text(
        "search:\n  default_recall_level: deep\n  fast:\n"
        "    max_results: 19\n    context_max_tokens: 203\n"
    )

    output = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from oam.config import load_config; "
            "from oam.contracts.search import SearchRequest; import sys; "
            "c = load_config(sys.argv[1]).config; "
            "print(c.resource.max_bytes, c.search.fast.fused_candidates, "
            "c.search.fast.max_results, c.chunk.ingestion.target_estimated_tokens, "
            "c.search.normal.context_max_tokens, c.search.fast.context_max_tokens, "
            "c.index.insight_consolidation_delay_hours, "
            "SearchRequest(query='events').context_limit(c))",
            str(override),
        ],
        cwd=tmp_path,
        text=True,
    )

    assert output.strip() == "12345 128 19 37 101 203 48.0 16000"


def test_missing_canonical_numeric_limit_is_not_filled_by_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oam import paths

    base = yaml.safe_load((REPOSITORY_ROOT / "configs" / "defaults.yaml").read_text())
    del base["resource"]["max_bytes"]
    canonical = tmp_path / "canonical.yaml"
    canonical.write_text(yaml.safe_dump(base))
    monkeypatch.setattr(paths, "config_defaults_path", lambda: canonical)

    with pytest.raises(ConfigurationError, match="resource.max_bytes"):
        load_config(canonical)


def test_fixed_and_reserved_settings_can_be_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oam import paths

    base = yaml.safe_load((REPOSITORY_ROOT / "configs" / "defaults.yaml").read_text())
    for key in ("contract_version", "evidence", "audit", "backup"):
        base.pop(key, None)
    base["chunk"]["ingestion"].pop("extractable_overlap_estimated_tokens", None)
    for key in ("relation_hops", "ann_iterative_scan"):
        base["search"].pop(key, None)
    base["index"].pop("semantic_link_ann_iterative_scan", None)
    base["planner"].pop("max_calls", None)
    for key in ("max_reports", "max_chats"):
        base["user"].pop(key, None)
    for key in ("protocol", "capabilities"):
        base["models"]["decision"].pop(key, None)
    base["models"]["embedding"].pop("protocol", None)
    base["models"]["vlm"].pop("capabilities", None)

    canonical = tmp_path / "canonical.yaml"
    canonical.write_text(yaml.safe_dump(base))
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(
        """\
contract_version: "0.0.1"
chunk:
  ingestion:
    extractable_overlap_estimated_tokens: 0
search:
  relation_hops: 2
  ann_iterative_scan: strict_order
index:
  semantic_link_ann_iterative_scan: strict_order
planner:
  max_calls: 1
user:
  max_reports: 100
  max_chats: 1000
evidence:
  default_retention_days: 365
audit:
  retention_days: 90
backup:
  retention_days: 30
models:
  decision:
    protocol: system_one
    capabilities: [decision]
  embedding:
    protocol: openai_compatible
  vlm:
    capabilities: [text, vision]
"""
    )
    monkeypatch.setattr(paths, "config_defaults_path", lambda: canonical)

    resolved = load_config(canonical)
    assert resolved.sha256 == load_config(legacy).sha256


def test_canonical_config_enables_l2_and_profile_model_roles() -> None:
    config = load_config(REPOSITORY_ROOT / "configs" / "oam.yaml").config

    assert config.index.insights_enabled is True
    assert config.profile.enabled is True
    assert {"insights", "profile"} <= config.required_model_roles()
    assert config.required_unbound_roles() == set()


def test_operator_config_can_disable_l2_and_profile_model_roles(tmp_path: Path) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text(
        "index:\n  insights_enabled: false\nprofile:\n  enabled: false\n"
        "models:\n  reasoning_effort:\n    insights: null\n    profile: null\n"
    )

    config = load_config(path).config

    assert config.index.insights_enabled is False
    assert config.profile.enabled is False
    assert config.required_model_roles() == {"abstract", "embedding", "extraction"}
    assert config.required_unbound_roles() == set()


@pytest.mark.parametrize("delay_hours", [0, -1])
def test_insight_consolidation_rejects_nonpositive_delay(tmp_path: Path, delay_hours: int) -> None:
    path = tmp_path / "oam.yaml"
    path.write_text(f"index:\n  insight_consolidation_delay_hours: {delay_hours}\n")

    with pytest.raises(ConfigurationError, match="greater than 0"):
        load_config(path)


@pytest.mark.parametrize(
    ("insights_enabled", "profile_enabled", "expected_optional_roles"),
    [
        (False, False, set()),
        (True, False, {"insights"}),
        (False, True, {"profile"}),
        (True, True, {"insights", "profile"}),
    ],
)
def test_l2_and_profile_switches_independently_control_required_model_roles(
    insights_enabled: bool, profile_enabled: bool, expected_optional_roles: set[str]
) -> None:
    base = load_config(REPOSITORY_ROOT / "configs" / "oam.yaml").config
    config = base.model_copy(
        update={
            "index": base.index.model_copy(update={"insights_enabled": insights_enabled}),
            "profile": base.profile.model_copy(update={"enabled": profile_enabled}),
        }
    )

    assert (
        config.required_model_roles()
        == {
            "abstract",
            "embedding",
            "extraction",
        }
        | expected_optional_roles
    )


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ("pool_min_size: 11", "pool_min_size cannot exceed api_pool_max"),
        ("pool_min_size: 2\n  worker_pool_max: 1", "pool_min_size cannot exceed worker_pool_max"),
    ],
)
def test_database_pool_sizes_are_validated_at_config_load(tmp_path, settings, message):
    path = tmp_path / "invalid-pool.yaml"
    path.write_text("database:\n  " + settings + "\n")
    with pytest.raises(ConfigurationError, match=message):
        load_config(path)


def test_pool_acquire_timeout_rejects_non_finite_value(tmp_path):
    path = tmp_path / "invalid-pool-timeout.yaml"
    path.write_text("database:\n  pool_acquire_timeout_seconds: .inf\n")
    with pytest.raises(ConfigurationError, match="pool_acquire_timeout_seconds"):
        load_config(path)


def test_disabled_resource_abstract_does_not_require_abstract_model():
    config = load_config(REPOSITORY_ROOT / "configs/oam.yaml").config
    config = config.model_copy(
        update={"resource": config.resource.model_copy(update={"generate_abstract": False})}
    )
    assert "abstract" not in config.required_model_roles()


def test_audio_asr_uses_configured_environment_names(tmp_path):
    path = tmp_path / "audio.yaml"
    path.write_text(
        "resource:\n  asr_endpoint_env: AUDIO_URL\n  asr_api_key_env: AUDIO_KEY\n"
        "  max_audio_seconds: 245\n"
    )
    resource = load_config(path).config.resource
    assert (resource.asr_endpoint_env, resource.asr_api_key_env) == ("AUDIO_URL", "AUDIO_KEY")
    assert resource.max_audio_seconds == 245


def test_pdf_layout_text_grouping_can_be_enabled_in_yaml(tmp_path):
    selected = tmp_path / "selected.yaml"
    selected.write_text("resource:\n  pdf_layout_text_grouping: true\n")

    resolved = load_config(selected).config.resource
    assert resolved.pdf_layout_text_grouping is True


@pytest.mark.parametrize("capabilities", [None, ["embeddings"], ["embeddings", "image_embeddings"]])
def test_default_resource_page_index_requires_image_embeddings(tmp_path, capabilities):
    from oam.indexing.identity import index_generation

    binding = None if capabilities is None else {"capabilities": capabilities}
    values = {"models": {"embedding": binding}}
    environment = {
        "VLM_MODEL": "synthetic-vlm",
        "VLM_BASE_URL": "http://127.0.0.1:9",
        "VLM_API_KEY": "synthetic",
        "OAM_EMBEDDING_MODEL": "synthetic-embedding",
        "OAM_EMBEDDING_URL": "http://127.0.0.1:9",
        "OAM_EMBEDDING_KEY": "synthetic",
    }
    config_file = tmp_path / "page-index.yaml"
    config_file.write_text(yaml.safe_dump(values))
    default = load_config(config_file).config
    generation = index_generation(default, environment)
    assert generation.endswith("_resource_pages_v1") is (
        capabilities is not None and "image_embeddings" in capabilities
    )
    restricted = load_config(config_file, environment={"OAM_LIBRARY_MODALITIES": "text"}).config
    assert index_generation(restricted, environment) == generation


def test_removed_inspector_shortcuts_fail_configuration(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("auth: {dev_inspector_collections: [{tenant_id: team, user_id: Alice}]}")
    with pytest.raises(ConfigurationError, match="dev_inspector_collections"):
        load_config(path)
