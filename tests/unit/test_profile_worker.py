import hashlib
import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from oam.config import load_config
from oam.models.runtime import ModelOutputTooLongError, Usage
from oam.profiles import worker
from oam.profiles.document import InvalidProfileDocument
from oam.profiles.inputs import ProfileInputs
from oam.profiles.service import profile_identity
from oam.tokens import resolve_counter
from oam.workers.claims import ClaimedWork


@pytest.mark.parametrize(
    "mode",
    [
        "success",
        "compact",
        "incremental_compact",
        "custom",
        "generation_fails",
        "invalid_document",
        "invalid_incremental_document",
        "cancel_after_embed",
        "embedding_timeout",
        "incremental",
        "incremental_no_change",
        "baseline_changed",
        "oversized_baseline",
        "changed",
        "retracted",
        "old_omitted",
        "pending",
        "baseline_scrubbed",
        "prepare_inputs",
        "failed_insight",
        "initial_guard_failure",
        "structured_retry",
        "structured_exhausted",
    ],
)
@pytest.mark.parametrize("profile_id", [None, "work"])
def test_slow_embedding_renews_lease_and_preserves_usage(monkeypatch, mode, profile_id) -> None:
    config = load_config(Path(__file__).parents[2] / "configs/oam.yaml").config
    schema = (
        {
            "type": "object",
            "properties": {
                "events": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"topic": {"type": "string"}},
                        "required": ["topic"],
                    },
                }
            },
            "required": ["events"],
        }
        if mode.startswith("structured_")
        else None
    )
    if mode == "oversized_baseline":
        config = config.model_copy(
            update={"profile": config.profile.model_copy(update={"max_input_tokens": 1500})}
        )
    claim = ClaimedWork("t", "u", "w", "op", "refresh_profile", "a", 1, datetime.now(UTC))
    item: dict[str, Any] = {
        "id": "f",
        "kind": "fact",
        "text": "Prefers English",
        "source_passages": [{"source_id": "s", "source_version": 1, "passage_id": "p"}],
    }
    instruction = (
        "List events"
        if schema is not None
        else "Summarize only the user's language preferences."
        if mode == "custom"
        else None
    )
    inputs = ProfileInputs(b"i" * 32, b"s" * 32, {"f": item}, (), 0, 0, 0, (), 1, [item], {"f"}, 0)
    if mode in {"compact", "incremental_compact"}:
        assert config.profile.evidence_packing == "compact"
        item["source_passages"][0].update(text="Use English.", event_time=None, locator={})
        item.update(support_memory_ids=["m"], text_truncated=False, source_passages_truncated=False)
        insight = {
            **item,
            "kind": "insight",
            "id": "i",
            "insight_id": "i1",
            "revision": 2,
            "text": "Has language preferences",
        }
        inputs.prompt_inputs.append(insight)
        inputs.supported["i"] = insight
        inputs.eligible_support_ids.add("i")
    if instruction:
        exact_field = {
            "key": "date_of_birth",
            "value": "1990-05-10",
            "supports": [{"resource_id": "basic", "resource_version": 1}],
        }
        inputs = replace(
            inputs,
            exact_fields=(exact_field,),
            eligible_support_ids={"f", "profile_resource:basic:1"},
        )
    if mode == "prepare_inputs":
        inputs = replace(inputs, pending_inputs=1, waiting_source_ids=("s",))
    if mode == "failed_insight":
        inputs = replace(inputs, pending_inputs=1, failed_inputs=1)
    baseline: dict[str, Any] | None = None
    if mode in {
        "invalid_incremental_document",
        "incremental_compact",
        "incremental",
        "incremental_no_change",
        "baseline_changed",
        "oversized_baseline",
        "changed",
        "retracted",
        "old_omitted",
        "pending",
        "baseline_scrubbed",
    }:
        recipe_identity = profile_identity(
            bytes(32),
            None,
            config.profile.max_input_tokens,
            ((config.models.embedding.query_prefix or "") if config.models.embedding else ""),
            "o200k_base",
            config.profile.max_memory_tokens,
        )
        recipe = hashlib.sha256(recipe_identity + worker.INCREMENTAL_SYSTEM.encode()).hexdigest()
        old_key = hashlib.sha256(b"old").hexdigest()
        new_key = hashlib.sha256(b"f").hexdigest()
        old_item = {
            "id": "old",
            "kind": "fact",
            "text": "The user likes sailing",
            "source_passages": [
                {"source_id": "old-source", "source_version": 1, "passage_id": "old-passage"}
            ],
        }
        inputs.supported["old"] = old_item
        inputs.stored_support_inputs.extend([old_item, item])
        inputs.eligible_support_ids.add("old")
        inputs.manifest.update(
            {"units": {old_key: "v1", new_key: "v2"}, "sources": {"s": 1}, "exact": "x"}
        )
        baseline = {
            "profile_revision": 1,
            "instruction": None,
            "content": (
                "## Main content\n\n- The user likes sailing [1]."
                "\n\n## References\n\n1. Conversation old"
            ),
            "support_ids": ["old"],
            "references": [
                {
                    "support_id": "old",
                    "kind": "fact",
                    "passages": [
                        {
                            "source_id": "old-source",
                            "source_version": 1,
                            "passage_id": "old-passage",
                        }
                    ],
                }
            ],
            "input_manifest": {
                **inputs.manifest,
                "units": {old_key: "v1"},
                "examined": [old_key],
                "recipe": recipe,
            },
        }
        if mode == "incremental_compact":
            inputs.manifest["units"][hashlib.sha256(b"i").hexdigest()] = "v2"
            omitted = {**item, "id": "omitted", "text": "Large fact " * 40000}
            inputs.supported["omitted"] = omitted
            inputs.prompt_inputs.append(omitted)
            inputs.eligible_support_ids.add("omitted")
            inputs.manifest["units"][hashlib.sha256(b"omitted").hexdigest()] = "v2"
        if mode in {"old_omitted", "pending"}:
            baseline["input_manifest"]["units"][new_key] = "v2"
            if mode == "pending":
                baseline["input_manifest"]["pending"] = [new_key]
        if mode in {"changed", "retracted"}:
            baseline["content"] = baseline["content"].replace(
                "\n\n## References", "\n- The user uses French [2].\n\n## References"
            )
            baseline["support_ids"].append("f")
            baseline["input_manifest"]["units"][new_key] = "v1" if mode == "changed" else "v2"
            baseline["input_manifest"]["examined"].append(new_key)
            if mode == "retracted":
                inputs.manifest["units"].pop(new_key)
                inputs.supported.pop("f")
                inputs.eligible_support_ids.remove("f")
                inputs.stored_support_inputs.remove(item)
    if mode == "oversized_baseline":
        assert baseline is not None
        baseline["content"] = baseline["content"].replace("sailing", "sailing " * 1000)
    rank_scopes = []
    admitted_principal = "delegated-profile-requester"
    clock = {"now": 0, "expires": 0, "cancelled": False}
    target = profile_identity(
        inputs.identity,
        instruction,
        config.profile.max_input_tokens,
        ((config.models.embedding.query_prefix or "") if config.models.embedding else ""),
        "o200k_base",
        config.profile.max_memory_tokens,
        schema,
        profile_id=profile_id or "user",
        evidence_packing=config.profile.evidence_packing,
    )

    class Connection:
        inserted: Any = None
        stage: Any = None
        attempt_usage: Any = None
        attempt_failed = False
        deferred: Any = None
        prepared_attempt = False
        policy_clock_mode = None
        policy_paused = False
        profile_queries: list = []
        work_unit_status: str | None = None
        operation_status: str | None = None
        retry_state: Any = None
        attempts_remaining = 0 if mode == "structured_exhausted" else 3

        def transaction(self):
            return nullcontext()

        def cursor(self):
            return self

        def execute(self, query, params=()):
            self.row = None
            if (
                "FROM profiles" in query
                or query.startswith("UPDATE profiles")
                or "profile_refresh_policies" in query
            ):
                self.profile_queries.append((query, params))
            if query.startswith("UPDATE profile_refresh_policies SET last_success_at"):
                self.policy_clock_mode = params[0]
            elif query.startswith("UPDATE profile_refresh_policies SET paused=true"):
                self.policy_paused = True
            elif "SELECT w.input_digest" in query:
                self.row = (
                    target,
                    ["initial"] if mode in {"prepare_inputs", "failed_insight"} else [],
                    inputs.scope_identity.hex() if profile_id else None,
                    instruction,
                    "auto",
                    profile_id or "user",
                    admitted_principal,
                    False,
                    None,
                    schema,
                    None,
                )
            elif query.startswith("UPDATE work_units SET status='queued'"):
                self.deferred = params
                self.row = ("w",)
            elif query.startswith("UPDATE attempts SET disposition='succeeded'"):
                self.prepared_attempt = True
            elif "SET lease_expires_at" in query:
                self.row = (
                    ("w",) if clock["now"] <= clock["expires"] or clock["expires"] == 0 else None
                )
                if self.row:
                    clock["expires"] = clock["now"] + params[0]
            elif "SELECT published_seq" in query:
                self.row = (0,)
            elif "SELECT COALESCE(MAX(profile_revision)" in query:
                self.row = (1,)
            elif query.startswith("INSERT INTO profiles"):
                self.inserted = params
            elif query.startswith("UPDATE operations SET status='succeeded'"):
                self.stage = params[0].obj
                self.operation_status = "succeeded"
            elif query.startswith("UPDATE work_units SET status=CASE"):
                retryable = params[0]
                status = (
                    "queued" if retryable and self.attempts_remaining > 0 else "failed_terminal"
                )
                self.work_unit_status = None if clock["cancelled"] else status
                self.row = None if clock["cancelled"] else (status,)
            elif query.startswith("SELECT 1 FROM work_units") and "status='cancelled'" in query:
                self.row = (1,) if clock["cancelled"] else None
            elif query.startswith("UPDATE attempts SET disposition='failed'"):
                self.attempt_failed = True
                self.attempt_usage = params[0].obj if params[0] is not None else None
            elif (
                query.startswith("UPDATE operations SET status='running'")
                and "retry_count" in query
            ):
                self.retry_state = params[0].obj
                self.operation_status = "running"
            elif query.startswith("UPDATE operations SET status='partial_failed'"):
                self.stage = params[0].obj
                self.operation_status = "partial_failed"
            return self

        def fetchone(self):
            return self.row

    connection = Connection()
    pool = SimpleNamespace(connection=lambda **kwargs: nullcontext(connection))
    monkeypatch.setattr(worker, "bind_user", lambda *_: None)

    def latest_snapshot(connection_arg, authority_arg, selected_profile_id="user"):
        assert selected_profile_id == (profile_id or "user")
        return baseline

    monkeypatch.setattr(worker, "_latest_snapshot", latest_snapshot)
    monkeypatch.setattr(worker, "claim_generation", lambda *_: "gen")
    monkeypatch.setattr(worker, "load_profile_inputs", lambda *a, **k: inputs)

    def prepare_dependencies(connection_arg, authority, config_arg, source_ids):
        assert authority.principal_id == admitted_principal
        assert (authority.tenant_id, authority.user_id) == (claim.tenant_id, claim.user_id)
        assert authority.capabilities == frozenset({"memory:read", "memory:append"})
        return ["consolidate"]

    monkeypatch.setattr(worker, "prepare_profile_dependencies", prepare_dependencies)

    def rank_candidates(*args, **kwargs):
        rank_scopes.append(kwargs.get("candidate_ids"))
        if mode == "incremental_compact":
            return {unit: 0.1 for unit in kwargs["candidate_ids"]}
        return {unit: 0.1 for unit in inputs.supported} if mode == "compact" else {"f": 0.1}

    monkeypatch.setattr(worker, "citation_counts", lambda *_: {})
    monkeypatch.setattr(worker, "rank_profile_candidates", rank_candidates)

    def guard(*args):
        if mode == "initial_guard_failure":
            raise worker.StaleProfileWork("initial ownership check failed")
        if clock["cancelled"]:
            raise worker.StaleProfileWork("cancelled")
        if clock["expires"] and clock["now"] > clock["expires"]:
            raise worker.StaleProfileWork("expired")

    monkeypatch.setattr(worker, "_guard", guard)

    counter = resolve_counter(config.tokenizer)
    monkeypatch.setattr(
        worker, "resolve_counter", lambda *_: pytest.fail("worker must reuse runtime counter")
    )

    class Models:
        ingestion_counter = counter

        def embed(self, *args, **kwargs):
            assert mode != "prepare_inputs", "Preparation must not call models"
            assert mode not in {"retracted", "old_omitted"}
            self.query = args[0][0]
            clock["now"] += 150
            if mode == "embedding_timeout":
                raise httpx.ReadTimeout("embedding timed out")
            if mode == "cancel_after_embed":
                clock["cancelled"] = True
            return SimpleNamespace(
                vectors=((1.0,),),
                usage=SimpleNamespace(model_dump=lambda **kwargs: {"input_tokens": 2}),
            )

        def generate(self, *args, **kwargs):
            assert mode not in {"retracted", "old_omitted"}
            assert mode != "embedding_timeout"
            self.system = kwargs["system"]
            self.request = json.loads(kwargs["user"])
            clock["now"] += 150
            if mode == "generation_fails":
                raise ModelOutputTooLongError(
                    "truncated", usage=Usage(input_tokens=10, output_tokens=4, total_tokens=14)
                )
            content = json.dumps({"content": "English [1]", "support_ids": ["f"]})
            if mode == "invalid_document":
                content = json.dumps({"content": "Private draft", "support_ids": ["unknown"]})
            if schema is not None:
                assert self.request["response_schema"] == schema
                content = json.dumps(
                    {"content": {"events": [{"year": 2000}]}, "support_ids": ["f"]}
                )
            if baseline is not None and mode != "oversized_baseline":
                assert "Existing blocks" in kwargs["system"]
                emitted = self.request["inputs"]
                if mode == "incremental_compact" and profile_id is None:
                    assert [value["id"] for value in emitted] == ["i"]
                    assert emitted[0]["supporting_facts"] == [
                        {"id": "f", "text": "Prefers English"}
                    ]
                    assert "inputs[].supporting_facts[].id" in self.system
                    assert "inputs[].id only" not in self.system
                    assert "The user likes sailing" in self.system
                else:
                    expected = ["f", "i"] if mode == "incremental_compact" else ["f"]
                    assert [value["id"] for value in emitted] == expected
                content = (
                    json.dumps({"no_change": True, "edits": []})
                    if mode == "incremental_no_change"
                    else json.dumps(
                        {
                            "no_change": False,
                            "edits": [
                                {
                                    "action": "add",
                                    "text": "- The user prefers English [1].",
                                    "support_ids": ["f"],
                                }
                            ],
                        }
                    )
                )
                if mode == "baseline_changed":
                    baseline["profile_revision"] = 2
                if mode == "baseline_scrubbed":
                    baseline["content"] = None
                if mode == "invalid_incremental_document":
                    content = '{"Private draft": true}'
            return SimpleNamespace(
                content=content,
                usage=SimpleNamespace(
                    model_dump=lambda **kwargs: {"input_tokens": 10, "output_tokens": 4}
                ),
            )

    if mode == "initial_guard_failure":
        with pytest.raises(worker.StaleProfileWork):
            worker.process_profile_claim(
                config,
                "unused",
                models=Models(),
                pool=cast(Any, pool),
                claim=claim,
                worker_id="worker",
            )
        failure_query, failure_params = connection.profile_queries[-1]
        assert "COALESCE(failed.stage_state->>'profile_id','user')" in failure_query
        assert failure_params == ("t", "u", "op")
        return

    if mode == "embedding_timeout":
        with pytest.raises(httpx.ReadTimeout):
            worker.process_profile_claim(
                config,
                "unused",
                models=Models(),
                pool=cast(Any, pool),
                claim=claim,
                worker_id="worker",
            )
        assert connection.attempt_failed
        assert connection.stage["error"] == "ReadTimeout"
        return

    if mode == "cancel_after_embed":
        with pytest.raises(worker.StaleProfileWork):
            worker.process_profile_claim(
                config,
                "unused",
                models=Models(),
                pool=cast(Any, pool),
                claim=claim,
                worker_id="worker",
            )
        assert connection.inserted is None
        assert connection.stage is None
        assert connection.attempt_usage["embedding_usage"] == {"input_tokens": 2}
        return

    if mode in {
        "generation_fails",
        "invalid_document",
        "invalid_incremental_document",
        "structured_retry",
        "structured_exhausted",
    }:
        error_type = (
            ModelOutputTooLongError
            if mode == "generation_fails"
            else InvalidProfileDocument
            if mode.startswith("structured_")
            else ValueError
        )
        with pytest.raises(error_type):
            worker.process_profile_claim(
                config,
                "unused",
                models=Models(),
                pool=cast(Any, pool),
                claim=claim,
                worker_id="worker",
            )
        assert connection.inserted is None
        assert connection.attempt_failed
        assert connection.attempt_usage["embedding_usage"] == {"input_tokens": 2}
        if mode == "structured_retry":
            assert not connection.policy_paused
            assert connection.work_unit_status == "queued"
            assert connection.operation_status == "running"
            assert connection.retry_state["last_retry_error"]["error"] == "InvalidProfileDocument"
            assert "events[0].topic" in connection.retry_state["last_retry_error"]["error_detail"]
            assert connection.retry_state["last_retry_error"]["usage"] == {
                "input_tokens": 10,
                "output_tokens": 4,
            }
            assert connection.stage is None
            assert "Private" not in json.dumps(connection.retry_state)
            return
        assert connection.profile_queries[-1][1] == ("t", "u", "op")
        assert connection.stage["embedding_usage"] == {"input_tokens": 2}
        assert connection.stage["usage"]["input_tokens"] == 10
        assert connection.stage["usage"]["output_tokens"] == 4
        if mode == "structured_exhausted":
            assert connection.policy_paused
            assert connection.work_unit_status == "failed_terminal"
            assert connection.operation_status == "partial_failed"
            assert connection.stage["error"] == "InvalidProfileDocument"
            assert "events[0].topic" in connection.stage["error_detail"]
            return
        if mode == "invalid_document":
            assert connection.policy_paused
            assert connection.work_unit_status == "failed_terminal"
            assert connection.stage["error"] == "InvalidProfileDocument"
            assert connection.stage["error_detail"] == "Profile generation cited unsupported input"
            assert "Private draft" not in json.dumps(connection.stage)
        if mode == "invalid_incremental_document":
            assert connection.stage["error"] == "InvalidProfileDocument"
            assert (
                connection.stage["error_detail"]
                == "Profile incremental response has invalid fields"
            )
            assert "Private draft" not in json.dumps(connection.stage)
        return

    if mode in {"baseline_changed", "baseline_scrubbed"}:
        with pytest.raises(worker.StaleProfileWork, match="baseline changed"):
            worker.process_profile_claim(
                config,
                "unused",
                models=Models(),
                pool=cast(Any, pool),
                claim=claim,
                worker_id="worker",
            )
        assert connection.inserted is None
        return

    models = Models()
    worker.process_profile_claim(
        config, "unused", models=models, pool=cast(Any, pool), claim=claim, worker_id="worker"
    )
    if mode == "prepare_inputs":
        assert connection.inserted is None
        assert connection.deferred[0] == ["consolidate"]
        assert connection.prepared_attempt
        assert not connection.attempt_failed
        return
    assert connection.inserted is not None
    assert connection.inserted[2] == (profile_id or "user")
    if mode == "compact":
        emitted = models.request["inputs"]
        if profile_id is None:
            assert [unit["id"] for unit in emitted] == ["i"]
            assert emitted[0]["supporting_facts"] == [{"id": "f", "text": "Prefers English"}]
            assert "supporting_facts[].id" in models.system
        else:
            assert emitted == inputs.prompt_inputs
            assert "supporting_facts" not in models.system
        assert connection.inserted[7].obj[0]["support_id"] == "f"
        assert connection.inserted[-1].obj == {"selected": 2, "unexamined": 0, "budget_omitted": 0}
        assert connection.inserted[-2].obj["examined"] == sorted(
            hashlib.sha256(unit).hexdigest() for unit in (b"i", b"f")
        )
        return
    if mode == "incremental_compact":
        assert set(rank_scopes[0]) == {"i", "f", "omitted"}
        assert connection.stage["mode"] == "incremental"
        assert "English [2]" in connection.inserted[4]
        assert [ref["support_id"] for ref in connection.inserted[7].obj] == ["old", "f"]
        manifest = connection.inserted[-2].obj
        assert manifest["examined"] == sorted(
            hashlib.sha256(unit).hexdigest() for unit in (b"old", b"f", b"i")
        )
        assert manifest["pending"] == [hashlib.sha256(b"omitted").hexdigest()]
        assert connection.inserted[-1].obj == {"selected": 3, "unexamined": 0, "budget_omitted": 1}
        if profile_id is None:
            assert manifest["packing"]["applied"] == "compact"
            assert manifest["packing"]["grouped_facts"] == 1
        else:
            assert "packing" not in manifest
        return
    if mode == "failed_insight":
        assert connection.stage["failed_inputs"] == 1
        assert connection.stage["generation_calls"] == 1
        assert connection.deferred is None
    if instruction:
        prefix = (config.models.embedding.query_prefix or "") if config.models.embedding else ""
        assert models.query == prefix + instruction
        assert models.system.startswith("Answer the user's instruction directly.")
        assert models.request["instruction"] == instruction
        assert connection.inserted[4] == "English [1]"
        assert [ref["support_id"] for ref in connection.inserted[7].obj] == ["f"]
    for query, params in connection.profile_queries:
        assert "profile_id=%s" in query
        assert (profile_id or "user") in params
    assert connection.policy_clock_mode == connection.stage["mode"]
    if mode in {"retracted", "old_omitted"}:
        assert "sailing [1]" in connection.inserted[4]
        assert "French" not in connection.inserted[4]
        assert connection.stage["mode"] == "incremental"
        assert connection.stage["generation_calls"] == 0
        assert connection.stage["usage"] == {}
        assert connection.inserted[-1].obj["unexamined"] == (mode == "old_omitted")
        assert connection.stage["pruned_blocks"] == (mode == "retracted")
        return
    if mode == "oversized_baseline":
        assert connection.stage["mode"] == "full"
        assert connection.stage["fallback_reason"] == "incremental_input_budget"
        assert connection.inserted[-2].obj["fallback_reason"] == "incremental_input_budget"
        assert rank_scopes == [["f"], None]
        assert "English [1]" in connection.inserted[4]
        assert connection.inserted[-2].obj["examined"] == [hashlib.sha256(b"f").hexdigest()]
        assert connection.inserted[-1].obj == {"selected": 1, "unexamined": 1, "budget_omitted": 0}
        return
    if baseline is not None:
        assert "sailing [1]" in connection.inserted[4]
        assert ("English [2]" in connection.inserted[4]) == (
            mode in {"incremental", "changed", "pending"}
        )
        assert "French" not in connection.inserted[4]
        assert connection.stage["mode"] == "incremental"
        assert connection.inserted[-2].obj["examined"] == sorted(inputs.manifest["units"])
    else:
        assert "English [1]" in connection.inserted[4]
    assert connection.inserted[-1].obj == {
        "unexamined": 0,
        "budget_omitted": 0,
        "selected": 2 if baseline else 1,
    }
    assert connection.stage["usage"] == {"input_tokens": 10, "output_tokens": 4}
    assert connection.stage["embedding_usage"] == {"input_tokens": 2}
