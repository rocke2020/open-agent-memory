import pytest
from pydantic import ValidationError

from oam.config import ConfigurationError, load_config
from oam.contracts.memory_settings import MemorySettingsPatch
from oam.db.memory_settings import MemorySettings


def test_conversation_batching_effective_options_inherit_unset_yaml_fields(tmp_path):
    path = tmp_path / "oam.yaml"
    path.write_text("ingest:\n  conversation_batching:\n    enabled: true\n    idle_seconds: 125\n")
    config = load_config(path).config
    settings = MemorySettings(
        revision=2,
        overrides={"conversation_batching_enabled": False, "conversation_batching_max_turns": 15},
    )

    options = settings.conversation_batching(config)
    assert options.model_dump() == {
        "enabled": False,
        "window_seconds": 180,
        "max_turns": 15,
        "idle_seconds": 125,
        "max_estimated_tokens": 100_000,
    }
    response = settings.response(config)
    assert response["baseline"]["conversation_batching_enabled"] is True
    assert response["effective"]["conversation_batching_enabled"] is False
    assert response["effective"]["conversation_batching_idle_seconds"] == 125


@pytest.mark.parametrize(
    "field,value",
    [
        ("enabled", 1),
        ("enabled", "false"),
        ("window_seconds", 0),
        ("max_turns", True),
        ("max_turns", 0),
        ("idle_seconds", "179"),
        ("idle_seconds", 1.5),
        ("max_estimated_tokens", 2**53),
    ],
)
def test_conversation_batching_rejects_non_strict_or_unsafe_values(tmp_path, field, value):
    import yaml

    key = f"conversation_batching_{field}"
    with pytest.raises(ValidationError, match=key):
        MemorySettingsPatch.model_validate({"expected_revision": 0, key: value})

    path = tmp_path / "oam.yaml"
    path.write_text(yaml.safe_dump({"ingest": {"conversation_batching": {field: value}}}))
    with pytest.raises(ConfigurationError, match=rf"ingest\.conversation_batching\.{field}"):
        load_config(path)
