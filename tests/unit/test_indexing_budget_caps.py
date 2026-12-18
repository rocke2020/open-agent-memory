"""Strict indexing reserves a bounded request before forwarding it to generation."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from oam.config import load_config
from oam.indexing.budget import (
    BatchBudgetModels,
    BatchGenerationBudgetUnavailable,
    GenerationBudgetUnavailable,
    SourceBudgetModels,
)
from oam.models.runtime import ModelResult, Usage

CONFIG = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config


class RecordingModels:
    _environment = {
        "VLM_MODEL": "test",
        "VLM_BASE_URL": "http://model.test",
        "VLM_API_KEY": "test",
    }

    def generate(self, role, **kwargs):
        return ModelResult(content=str(kwargs["max_output_tokens"]), usage=Usage())


class BudgetStore:
    """Replace PostgreSQL I/O while keeping request bound calculation and allocation real."""

    config = CONFIG
    key = ("tenant", "user")
    source = {"source_id": "a", "source_version": 1}
    generation_id = "generation"
    batch_id = "batch"
    claim = SimpleNamespace(attempt_id="attempt", operation_id="operation")

    def __init__(self, limit):
        if limit is not None:
            vlm = CONFIG.models.vlm.model_copy(update={"provider_output_token_bound": 64000})
            self.config = CONFIG.model_copy(
                update={"models": CONFIG.models.model_copy(update={"vlm": vlm})}
            )
        self.states = {
            "a": (
                {"index_generation_budget": {"limit": limit, "reserved_upper_tokens": 0}}
                if limit is not None
                else {}
            ),
            "b": {},
        }
        self.reservations = {}
        self.allocation = None

    @contextmanager
    def transaction(self):
        yield self

    def guard(self, connection):
        pass

    def execute(self, sql, args):
        if sql.startswith("SELECT o.operation_id"):
            source = args[2]
            row = (source, self.states[source])
        elif sql.startswith("UPDATE operations"):
            self.reservations[args[-1]] = args[0].obj["reserved_upper_tokens"]
            row = None
        elif sql.startswith("UPDATE l2_batch_groups"):
            self.allocation = args[0].obj[0]
            row = (1,)
        else:
            raise AssertionError(sql)
        return SimpleNamespace(fetchone=lambda: row)


@pytest.mark.parametrize(("limit", "cap"), [(100_000, 64_000), (None, None)])
def test_source_reserves_provider_bound_without_imposing_an_output_cap(limit, cap):
    store = BudgetStore(limit)
    reply = SourceBudgetModels(store, RecordingModels()).generate(
        "extraction", system="s", user="u", max_output_tokens=None, timeout_seconds=5
    )
    assert reply.content == "None"
    if cap is None:
        assert store.reservations == {}
    else:
        # Uncapped Chat serializes to 205 bytes. Only the provider bound is reserved.
        assert store.reservations == {"a": 64205}


@pytest.mark.parametrize(("limit", "cap"), [(100_000, 64_000), (None, None)])
def test_batch_reserves_one_provider_bound_without_imposing_an_output_cap(limit, cap):
    store = BudgetStore(limit)
    inputs = {
        "private_facts": [
            {"id": "m0", "source_refs": ["a:1"]},
            {"id": "m1", "source_refs": ["b:1"]},
        ],
        "envelope": {"facts": [{"id": "m0"}, {"id": "m1"}], "seed_ids": ["m0", "m1"]},
    }
    reply = BatchBudgetModels(store, RecordingModels(), inputs).generate(
        "insights", system="s", user="u", max_output_tokens=None, timeout_seconds=5
    )
    assert reply.content == "None"
    assert store.allocation is not None
    assert store.allocation["request_upper_tokens"] == (64205 if cap is not None else None)
    if cap is None:
        assert store.reservations == {}
        assert [
            source["attributed_upper_tokens"] for source in store.allocation["source_shares"]
        ] == [None, None]
    else:
        assert store.reservations == {"a": 32103}


@pytest.mark.parametrize("batch", [False, True])
def test_soft_output_guidance_cannot_guarantee_a_strict_budget(batch):
    store = BudgetStore(100_000)
    store.config = CONFIG
    models = RecordingModels()
    if batch:
        inputs = {
            "private_facts": [{"id": "m0", "source_refs": ["a:1"]}],
            "envelope": {"facts": [{"id": "m0"}], "seed_ids": ["m0"]},
        }
        client = BatchBudgetModels(store, models, inputs)
        expected = BatchGenerationBudgetUnavailable
    else:
        client = SourceBudgetModels(store, models)
        expected = GenerationBudgetUnavailable
    with pytest.raises(expected, match="bound"):
        client.generate("insights", system="s", user="u", max_output_tokens=1024, timeout_seconds=5)
    assert store.reservations == {}
