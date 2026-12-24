"""Deployment edits apply to newly accepted indexing work."""

import pytest

from oam.config import load_config
from oam.contracts.memory_settings import MemorySettingsPatch
from oam.db import memory_settings
from oam.db.memory_settings import LibrarySettings, MemorySettings


def test_indexing_settings_snapshot_keeps_accepted_values_after_later_edit():
    config = load_config("configs/oam.yaml").config
    accepted = MemorySettings(
        7,
        {
            "chunk_ingestion_target_estimated_tokens": 700,
            "chunk_ingestion_max_estimated_tokens": 900,
            "index_generation_token_budget": 150000,
        },
    )
    snapshot = accepted.indexing_snapshot(config)
    later = MemorySettings(
        8,
        {
            "chunk_ingestion_target_estimated_tokens": 1200,
            "chunk_ingestion_max_estimated_tokens": 1400,
            "index_generation_token_budget": 250000,
        },
    ).indexing_snapshot(config)
    changed = memory_settings.apply_indexing_snapshot(config, {"indexing_settings": later})
    resumed = memory_settings.apply_indexing_snapshot(changed, {"indexing_settings": snapshot})
    assert resumed.chunk.ingestion.target_estimated_tokens == 700
    assert resumed.chunk.ingestion.max_estimated_tokens == 900
    assert resumed.index.generation_token_budget == 150000
    assert snapshot["revision"] == 7
    assert changed.chunk.ingestion.target_estimated_tokens == 1200


def test_invalid_effective_chunk_pair_is_rejected_and_null_restores_baseline():
    config = load_config("configs/oam.yaml").config
    with pytest.raises(ValueError, match="target_estimated_tokens"):
        MemorySettings(1, {"chunk_ingestion_max_estimated_tokens": 1}).indexing_snapshot(config)
    patch = MemorySettingsPatch(expected_revision=1, index_generation_token_budget=None)
    assert patch.model_dump(exclude_unset=True) == {
        "expected_revision": 1,
        "index_generation_token_budget": None,
    }


def test_unlimited_budget_snapshot_stays_unlimited_when_later_configuration_sets_a_limit():
    config = load_config("configs/oam.yaml").config
    accepted = MemorySettings(0, {}).indexing_snapshot(config)
    edited = MemorySettings(1, {"index_generation_token_budget": 250000}).indexing_snapshot(config)
    later = memory_settings.apply_indexing_snapshot(config, {"indexing_settings": edited})
    resumed = memory_settings.apply_indexing_snapshot(later, {"indexing_settings": accepted})
    assert resumed.index.generation_token_budget is None
    assert later.index.generation_token_budget == 250000
    assert memory_settings.apply_indexing_snapshot(config, {}) is config


def test_yaml_chunk_conflict_keeps_recall_and_repair_settings_readable():
    config = load_config("configs/oam.yaml").config
    settings = MemorySettings(
        7, {"default_recall_level": "normal", "chunk_ingestion_max_estimated_tokens": 100}
    )

    assert settings.apply(config).search.default_recall_level == "normal"
    assert settings.response(config)["effective"]["chunk_ingestion_max_estimated_tokens"] == 100
    with pytest.raises(memory_settings.MemorySettingsInvalid, match="target_estimated_tokens"):
        settings.indexing_snapshot(config)


def test_library_retains_saved_abstract_preference_when_model_is_unavailable():
    config = load_config("configs/oam.yaml").config
    models = config.models.model_copy(
        update={
            "reasoning_effort": config.models.reasoning_effort.model_copy(update={"abstract": None})
        }
    )
    config = config.model_copy(
        update={
            "models": models,
            "resource": config.resource.model_copy(update={"generate_abstract": False}),
        }
    )
    settings = LibrarySettings(1, {"generate_abstract": True, "indexing_mode": "default"})

    assert settings.apply(config).resource.generate_abstract is False
    response = settings.response(config, can_write=True)
    assert response["overrides"]["generate_abstract"] is True
    assert response["overrides"]["indexing_mode"] == "generative"
    assert response["effective"]["indexing_mode"] == "generative"
    assert response["effective"]["generate_abstract"] is False
