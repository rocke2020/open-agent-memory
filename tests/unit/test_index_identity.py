from oam.config import ModelsConfig, load_config
from oam.paths import default_config_path


def test_concise_extraction_invalidates_prior_prompt_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_e2621ff78fdee6a06d170b921025404478e75e00bf24f0a2d594ba0d78841207"
    )


def test_event_time_grounding_invalidates_prior_extraction_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_f82942ddf971c342c92bf8d7247eee5fe3cb8dbc8125cfbfdf3ae2093e9fdbfb"
    )


def test_overflow_recipe_invalidates_legacy_generation_and_references_change_it():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    config = config.model_copy(
        update={
            "extraction": config.extraction.model_copy(
                update={
                    "group_max_passages": 1,
                    "reference_max_facts": 0,
                    "max_output_tokens": 4096,
                }
            )
        }
    )
    assert index_generation(config, {}) != (
        "gen_f9e12d2e715206e518c73347ad81901d748583d10233a745ebfbabd66f98d758"
    )
    enabled = config.model_copy(
        update={"extraction": config.extraction.model_copy(update={"reference_max_facts": 8})}
    )
    assert index_generation(enabled, {}) != index_generation(config, {})


def test_default_grouping_uses_a_distinct_generation_from_singletons():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    singleton = config.model_copy(
        update={"extraction": config.extraction.model_copy(update={"group_max_passages": 1})}
    )
    assert index_generation(config, {}) != index_generation(singleton, {})


def test_insight_consolidation_delay_does_not_invalidate_indexed_content(tmp_path):
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    path = tmp_path / "oam.yaml"
    path.write_text("index:\n  insight_consolidation_delay_hours: 2\n")
    tuned = load_config(path).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) == index_generation(tuned, {})


def test_insight_embedding_recipe_changes_only_an_insights_enabled_generation(monkeypatch):
    from oam.indexing import identity

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    enabled = config.model_copy(
        update={"index": config.index.model_copy(update={"insights_enabled": True})}
    )
    disabled = config.model_copy(
        update={"index": config.index.model_copy(update={"insights_enabled": False})}
    )
    enabled_generation = identity.index_generation(enabled, {})
    disabled_generation = identity.index_generation(disabled, {})

    monkeypatch.setattr(
        identity, "INSIGHT_RETRIEVAL_RECIPE", "different-purpose-recipe", raising=False
    )

    assert identity.index_generation(enabled, {}) != enabled_generation
    assert identity.index_generation(disabled, {}) == disabled_generation


def test_resource_completion_budget_invalidates_generated_resource_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    tuned = config.model_copy(
        update={"resource": config.resource.model_copy(update={"max_output_tokens": 8192})}
    )
    assert index_generation(config, {}) != index_generation(tuned, {})


def test_optional_completion_limits_reuse_default_index_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    previous_defaults = config.model_copy(
        update={
            "resource": config.resource.model_copy(update={"max_output_tokens": 4096}),
            "extraction": config.extraction.model_copy(update={"max_output_tokens": 64000}),
            "index": config.index.model_copy(update={"insight_max_output_tokens": 64000}),
        }
    )
    assert config.resource.max_output_tokens is None
    assert index_generation(config, {}) == index_generation(previous_defaults, {})


def test_vision_pixel_target_invalidates_resource_projection_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    tuned = config.model_copy(
        update={"resource": config.resource.model_copy(update={"max_pixels_per_image": 20_000_000})}
    )

    assert index_generation(config, {}) != index_generation(tuned, {})


def test_vision_preprocessing_recipe_invalidates_resource_projection_generation(monkeypatch):
    from oam.indexing import identity

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    current = identity.index_generation(config, {})
    monkeypatch.setattr(
        identity, "RESOURCE_VISION_RECIPE", "legacy-original-image-input", raising=False
    )

    assert identity.index_generation(config, {}) != current


def test_recall_tuning_does_not_invalidate_indexed_content_but_model_change_does():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    tuned = config.model_copy(
        update={
            "search": config.search.model_copy(
                update={
                    "normal": config.search.normal.model_copy(
                        update={"max_results": 12, "context_max_tokens": 13}
                    )
                }
            ),
        }
    )
    assert index_generation(config, {}) == index_generation(tuned, {})
    changed = config.model_copy(
        update={"index": config.index.model_copy(update={"embedding_dimensions": 768})}
    )
    assert index_generation(config, {}) != index_generation(changed, {})


def test_environment_model_name_is_part_of_index_generation_identity():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    models = ModelsConfig.model_validate(
        {
            "embedding": {
                "protocol": "openai_compatible",
                "model_env": "OAM_EMBEDDING_MODEL",
                "endpoint_env": "OAM_EMBEDDING_URL",
                "capabilities": ["embeddings"],
            },
        }
    )
    configured = config.model_copy(update={"models": models})
    environment = {
        "OAM_EMBEDDING_MODEL": "embedding-a",
        "OAM_EMBEDDING_URL": "http://model.test/v1",
    }

    first = index_generation(configured, environment)
    environment["OAM_EMBEDDING_MODEL"] = "embedding-b"

    assert first != index_generation(configured, environment)


def test_vlm_route_and_model_spelling_do_not_change_index_generation_identity():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config
    first = {
        "VLM_MODEL": "deepseek-flash",
        "VLM_BASE_URL": "https://api.deepseek.com/v1",
        "VLM_API_KEY": "first-secret",
        "OAM_EMBEDDING_MODEL": "synthetic",
        "OAM_EMBEDDING_URL": "http://embedding.test/v1",
        "OAM_EMBEDDING_KEY": "embedding-secret",
    }
    second = {
        **first,
        "VLM_MODEL": "deepseek/deepseek-flash",
        "VLM_BASE_URL": "https://tcai.example/v1",
        "VLM_API_KEY": "second-secret",
    }

    assert index_generation(config, first) == index_generation(config, second)


def test_extraction_prompt_revision_invalidates_index_generation(monkeypatch):
    from oam.indexing import identity

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    current = identity.index_generation(config, {})
    monkeypatch.setattr(identity, "INDEX_RECIPE", "oam-source-fact-insight-v24")
    assert identity.index_generation(config, {}) != current


def test_explicit_legacy_counter_preserves_compatible_prior_generation(monkeypatch):
    monkeypatch.setattr("oam.indexing.identity.INDEX_RECIPE", "oam-source-fact-insight-v38")
    from oam.config import TokenizerConfig
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(
        update={
            "models": ModelsConfig(),
            "tokenizer": TokenizerConfig(type="oam-unicode-quarter-v1"),
        }
    )
    assert (
        index_generation(config, {})
        == "gen_bcbbe1a13f79116323228293c323d0ec162fe99987a3a54822029f0cb3563c8b"
    )


def test_request_scheduling_limit_does_not_change_source_recipe_above_item_limit():
    from oam.config import EmbeddingModelBinding, ModelCapability, TokenizerConfig
    from oam.indexing.identity import index_generation

    binding = EmbeddingModelBinding(
        protocol="openai_compatible",
        model="synthetic",
        endpoint_env="VECTOR_URL",
        capabilities=frozenset({ModelCapability.EMBEDDINGS}),
        tokenizer=TokenizerConfig(type="cl100k_base"),
        max_input_tokens=8192,
        max_request_tokens=300000,
    )
    config = load_config(default_config_path()).config.model_copy(
        update={"models": ModelsConfig(embedding=binding)}
    )
    smaller = config.model_copy(
        update={
            "models": config.models.model_copy(
                update={"embedding": binding.model_copy(update={"max_request_tokens": 200000})}
            )
        }
    )
    assert index_generation(
        config, {"VECTOR_URL": "https://vector.example/v1"}
    ) == index_generation(smaller, {"VECTOR_URL": "https://vector.example/v1"})


def test_source_recipe_hashes_effective_embedding_counter_not_unused_general_counter():
    from oam.config import TokenizerConfig
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config
    assert config.models.embedding is not None
    binding = config.models.embedding.model_copy(
        update={
            "tokenizer": TokenizerConfig(type="cl100k_base"),
            "model": "fixture",
            "model_env": None,
            "api_key_env": None,
        }
    )
    selected = config.model_copy(update={"models": ModelsConfig(embedding=binding)})
    other_general = selected.model_copy(
        update={"tokenizer": TokenizerConfig(type="oam-unicode-quarter-v1")}
    )
    environment = {"OAM_EMBEDDING_URL": "https://vector.example/v1"}
    assert index_generation(selected, environment) == index_generation(other_general, environment)


def test_concept_and_instance_instructions_invalidate_prior_fact_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_25ed6dcf9b8a621fe89692fb906269f976e7ae0970f051b9c5932e81904630ab"
    )


def test_role_and_name_guidance_invalidates_prior_extraction_recipe():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_652d1e0e7a3652aaded5eb7bf715171f1bdeeaa9ec6dc58822ccd2feb8bd57a8"
    )


def test_whole_name_reference_priority_invalidates_old_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_864f6dd51a977631801bda44e1d94267ab3c91060c918180c4f8193b96dae552"
    )


def test_multiword_reference_recipe_does_not_reuse_short_window_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_ce018e33fab85c3fc26ef5805a915be43971dcbebbcaeb0c99248482b56ddcfd"
    )


def test_reference_diversity_invalidates_first_fact_per_name_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_272807effe1eefb7b933761805a9aeffefe9ecd2fb82591274835d871b4b66c9"
    )


def test_multi_name_coverage_invalidates_first_uncovered_name_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_b69e217062a6f388c26cfa314b8302a2c95c70a1c440eb5580ccf76907175a1a"
    )


def test_whole_designation_instructions_invalidate_previous_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_6bc8869d474ce143bc189002e3325d06b2acb037509f0a73fb59aae0645abb74"
    )


def test_distinguishing_descriptions_invalidate_prior_prompt_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_c045dd29a8c23d898628e84f44e1ddf4908041d4bc1efb13c4cd995d8de29d46"
    )


def test_reference_scope_and_locations_invalidate_previous_generation():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_84b2cd37bbe2bdd8ee8101ef2c2c897c15a8bcea675d6a5ccd35b14fbcefb2bf"
    )


def test_narrative_scope_invalidates_prior_extraction_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_5c98c9dfd2677f8fef43c12c67cf78d7b509681652ca7dd4220cd2f0855ca05d"
    )


def test_response_wide_handles_invalidate_prior_extraction_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_a7aa858c7fcc9fb11610fd14637af6c1079bb2da07c40e743f47856a0304f512"
    )


def test_entity_label_scope_invalidates_prior_extraction_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_dac208df2bb28e833c5aac43ebedd9a0ac95e1c95b984ed8f36164e1ea465bb1"
    )


def test_complete_delimited_names_invalidate_prior_reference_selection():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_caed6c2cc41239748fdaf39d1511aad06c38bdf347042cf2d24cc7c1c31ae4b1"
    )


def test_distinct_local_instances_invalidate_prior_extraction_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_e7d778af2a03e599758ac23c118042e6a8d288efc87143356ffb0fee6cd9da5a"
    )


def test_fact_category_default_invalidates_prior_extraction_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_ef41cd51a79ef179721d9bbd81a80e14f42e123949b5f86e446341e5e59b026a"
    )


def test_referent_scope_invalidates_prior_extraction_checkpoints():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_1dfb25d5904842c83c64932893adaccb792329616733984136e04efedaca9545"
    )


def test_general_alias_extraction_uses_a_new_index_recipe():
    from oam.indexing.identity import index_generation

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    assert index_generation(config, {}) != (
        "gen_9bb9400e8d7fcdcd77f1ee81e8614a349e08de3dcf947ae82c6a499f62682264"
    )


def test_selective_extraction_with_aliases_invalidates_prior_checkpoints(monkeypatch):
    from oam.indexing import identity

    config = load_config(default_config_path()).config.model_copy(update={"models": ModelsConfig()})
    current = identity.index_generation(config, {})
    for previous in (
        "oam-source-fact-insight-v77",
        "oam-source-fact-insight-v78",
        "oam-source-fact-insight-v79",
        "oam-source-fact-insight-v80",
        "oam-source-fact-insight-v81",
        "oam-source-fact-insight-v82",
        "oam-source-fact-insight-v83",
        "oam-source-fact-insight-v84",
        "oam-source-fact-insight-v85",
        "oam-source-fact-insight-v86",
        "oam-source-fact-insight-v87",
        "oam-source-fact-insight-v88",
        "oam-source-fact-insight-v89",
        "oam-source-fact-insight-v90",
        "oam-source-fact-insight-v91",
        "oam-source-fact-insight-v92",
        "oam-source-fact-insight-v93",
        "oam-source-fact-insight-v94",
        "oam-source-fact-insight-v95",
    ):
        monkeypatch.setattr(identity, "INDEX_RECIPE", previous)
        assert identity.index_generation(config, {}) != current
