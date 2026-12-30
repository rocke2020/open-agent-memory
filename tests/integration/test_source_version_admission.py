import hashlib
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import psycopg
import pytest

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.inspection import SourceInspector
from oam.db.sources import AcceptSource, SourceNotFound, SourceRepository, SourceVersionConflict

pytestmark = pytest.mark.integration


@pytest.fixture
def source_database():
    dsn = os.environ.get("OAM_TEST_POSTGRES_DSN")
    if not dsn or os.environ.get("OAM_TEST_POSTGRES_ISOLATED") != "1":
        pytest.skip("requires an explicitly isolated PostgreSQL database")
    with (
        psycopg.connect(dsn, autocommit=True) as connection,
        connection.transaction(force_rollback=True),
    ):
        tenant = f"version-{uuid4().hex}"
        connection.execute("INSERT INTO tenants(tenant_id,state) VALUES (%s,'active')", (tenant,))
        connection.execute(
            "INSERT INTO principals(tenant_id,principal_id,role,state) "
            "VALUES (%s,'writer','writer','active')",
            (tenant,),
        )
        connection.execute(
            "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime) "
            "VALUES (%s,'scope','synthetic','test','persistent')",
            (tenant,),
        )
        connection.execute("SET LOCAL ROLE oam_api")
        authority = AuthorizedUser(
            "key",
            tenant,
            "writer",
            "scope",
            frozenset({"memory:append", "memory:read", "resource:write", "source:delete"}),
        )
        bind_user(connection.cursor(), authority)
        yield connection, authority


def command(version=1, **changes):
    content = f"source version {version}".encode()
    original = AcceptSource(
        source_id="source",
        source_version=version,
        input_role="interaction",
        resource_type=None,
        media_type="text/plain",
        original_bytes=content,
        evidence_id=f"evidence{version}",
        content_text=None,
        learning_eligible=True,
        operation_id=f"operation{version}",
        operation_kind="index_interaction",
        schema_version=1,
        idempotency_key=f"request{version}",
        request_hash=hashlib.sha256(content).digest(),
        work_unit_id=f"work{version}",
        stage="index_source",
        generation_id="generation",
        attempts_remaining=1,
    )
    return replace(original, **changes)


def test_new_source_cannot_skip_version_one(source_database):
    connection, authority = source_database
    with pytest.raises(SourceVersionConflict):
        SourceRepository().accept(connection, authority, command(2))
    assert (
        connection.execute(
            "SELECT count(*) FROM sources WHERE tenant_id=%s", (authority.tenant_id,)
        ).fetchone()[0]
        == 0
    )


@pytest.mark.parametrize(
    "role,resource_type",
    [("interaction", None), ("evidence_resource", "evidence"), ("profile_resource", "profile")],
)
def test_public_input_watermark_preserves_replay_rollback_and_monotonicity(
    source_database, role, resource_type
):
    connection, authority = source_database
    repository = SourceRepository()

    def watermark():
        return connection.execute(
            "SELECT last_write_at FROM users WHERE tenant_id=%s AND user_id=%s",
            (authority.tenant_id, authority.user_id),
        ).fetchone()[0]

    first = command(input_role=role, resource_type=resource_type)
    assert watermark() is None
    with connection.transaction(force_rollback=True):
        repository.accept(connection, authority, first)
        assert watermark() is not None
    assert watermark() is None
    repository.accept(connection, authority, first)
    accepted = watermark()
    assert accepted is not None
    assert repository.accept(connection, authority, first).reused
    assert watermark() == accepted
    repository.accept(
        connection,
        authority,
        command(2, input_role=role, resource_type=resource_type, expected_active_version=1),
    )
    assert watermark() > accepted
    connection.execute(
        "UPDATE users SET last_write_at='2099-01-01T00:00:00Z' WHERE tenant_id=%s AND user_id=%s",
        (authority.tenant_id, authority.user_id),
    )
    future = watermark()
    repository.accept(
        connection,
        authority,
        command(3, input_role=role, resource_type=resource_type, expected_active_version=2),
    )
    assert watermark() == future


def test_source_replacement_requires_cas_and_preserves_original_bytes(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    first = command()
    repository.accept(connection, authority, first)
    second = command(2, expected_active_version=1)
    receipt = repository.accept(connection, authority, second)
    assert receipt.accepted_seq == 2
    rows = connection.execute(
        "SELECT source_version,status,original_bytes FROM source_versions "
        "WHERE tenant_id=%s ORDER BY source_version",
        (authority.tenant_id,),
    ).fetchall()
    assert [(version, status, bytes(content)) for version, status, content in rows] == [
        (1, "superseded", b"source version 1"),
        (2, "active", b"source version 2"),
    ]
    with pytest.raises(SourceVersionConflict):
        repository.accept(
            connection,
            authority,
            command(
                2,
                expected_active_version=1,
                idempotency_key="stale",
                operation_id="stale",
                evidence_id="stale",
                work_unit_id="stale",
            ),
        )
    assert (
        connection.execute(
            "SELECT accepted_seq FROM users WHERE tenant_id=%s", (authority.tenant_id,)
        ).fetchone()[0]
        == 2
    )
    assert repository.accept(connection, authority, first).reused is True


def test_source_replacement_cannot_omit_expected_version(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    repository.accept(connection, authority, command())
    with pytest.raises(SourceVersionConflict):
        repository.accept(connection, authority, command(2))
    assert (
        connection.execute(
            "SELECT active_version FROM sources WHERE tenant_id=%s", (authority.tenant_id,)
        ).fetchone()[0]
        == 1
    )


def test_server_assigns_document_revisions_and_idempotent_append(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    first = command(source_version=None, input_role="evidence_resource", resource_type="evidence")
    repository.accept(connection, authority, first)
    append = command(
        2,
        source_version=None,
        input_role="evidence_resource",
        resource_type="evidence",
        original_bytes=b"\nSecond line.",
        update_mode="append",
        max_bytes=1000,
    )
    result = repository.accept(connection, authority, append)
    assert result.accepted_seq == 2
    assert repository.accept(connection, authority, append).reused is True
    rows = connection.execute(
        "SELECT source_version,original_bytes,status FROM source_versions "
        "WHERE tenant_id=%s ORDER BY source_version",
        (authority.tenant_id,),
    ).fetchall()
    assert [(v, bytes(b), s) for v, b, s in rows] == [
        (1, b"source version 1", "superseded"),
        (2, b"source version 1\nSecond line.", "active"),
    ]


def test_append_requires_existing_text_and_checks_final_size(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    append = command(
        source_version=None,
        input_role="evidence_resource",
        resource_type="evidence",
        update_mode="append",
        max_bytes=5,
    )
    with pytest.raises(ValueError, match="existing text"):
        repository.accept(connection, authority, append)
    repository.accept(
        connection,
        authority,
        command(source_version=None, input_role="evidence_resource", resource_type="evidence"),
    )
    with pytest.raises(ValueError, match="byte limit"):
        repository.accept(connection, authority, replace(append, idempotency_key="append"))
    assert (
        connection.execute(
            "SELECT active_version FROM sources WHERE tenant_id=%s", (authority.tenant_id,)
        ).fetchone()[0]
        == 1
    )


def test_delete_excludes_every_version_and_reuses_cleanup_receipt(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    repository.accept(connection, authority, command())
    repository.accept(connection, authority, command(2, expected_active_version=1))

    first = repository.delete(
        connection,
        authority,
        source_id="source",
        resource_only=False,
        operation_id="cleanup",
        work_unit_id="cleanup-work",
        attempts_remaining=2,
    )
    again = repository.delete(
        connection,
        authority,
        source_id="source",
        resource_only=False,
        operation_id="ignored",
        work_unit_id="ignored",
        attempts_remaining=2,
    )

    assert first.excluded_versions == (1, 2)
    assert first.cleanup_operation_id == again.cleanup_operation_id == "cleanup"
    assert first.policy_epoch == again.policy_epoch
    assert (
        repository.read_original(connection, authority, source_id="source", source_version=2)
        is None
    )
    assert connection.execute(
        "SELECT status,active_version FROM sources WHERE tenant_id=%s AND user_id=%s "
        "AND source_id='source'",
        (authority.tenant_id, authority.user_id),
    ).fetchone() == ("deleting", None)
    assert [
        row[0]
        for row in connection.execute(
            "SELECT status FROM source_versions WHERE tenant_id=%s AND user_id=%s "
            "AND source_id='source' ORDER BY source_version",
            (authority.tenant_id, authority.user_id),
        )
    ] == ["excluded", "excluded"]


def test_inspector_only_reads_current_resource_version(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    inspector = SourceInspector()
    first = command(source_version=None, input_role="evidence_resource", resource_type="evidence")
    repository.accept(connection, authority, first)
    repository.accept(
        connection,
        authority,
        command(
            2,
            input_role="evidence_resource",
            resource_type="evidence",
            expected_active_version=1,
        ),
    )

    listed = inspector.list_resources(connection, authority, after=None)
    assert [(item["resource_id"], item["active_version"]) for item in listed["items"]] == [
        ("source", 2)
    ]
    assert inspector.get_resource(connection, authority, "source")["active_version"] == 2
    assert inspector.get_original(connection, authority, "source") == (
        b"source version 2",
        "text/plain",
    )
    repository.delete(
        connection,
        authority,
        source_id="source",
        resource_only=True,
        operation_id="cleanup",
        work_unit_id="cleanup-work",
        attempts_remaining=2,
    )
    assert inspector.list_resources(connection, authority, after=None)["items"] == []
    assert inspector.get_resource(connection, authority, "source") is None
    assert inspector.get_original(connection, authority, "source") is None


def test_inspector_lists_supported_memory_until_source_deletion(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    inspector = SourceInspector()
    repository.accept(connection, authority, command())
    connection.execute(
        "UPDATE users SET index_generation_id='generation' WHERE tenant_id=%s AND user_id=%s",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,"
        "locator,normalized_text,generation_id,visible_from) "
        "VALUES (%s,%s,'passage','evidence1',1,'{}','A supported preference.',"
        "'generation',1)",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "INSERT INTO memories(tenant_id,user_id,memory_id,canonical_claim,"
        "assertion_kind,generation_id,visible_from) "
        "VALUES (%s,%s,'fact','A supported preference.','stated','generation',1)",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
        "support_kind,span) VALUES (%s,%s,'fact','evidence1','passage','exact','{}')",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "INSERT INTO search_units(tenant_id,user_id,unit_id,source_id,source_version,"
        "evidence_id,memory_id,kind,origin,content_text,generation_id,embedding,"
        "lexical_text,locator) VALUES (%s,%s,'fact','source',1,'evidence1','fact',"
        "'fact','memory','A supported preference.','generation',%s::vector,"
        "'A supported preference.','{}')",
        (authority.tenant_id, authority.user_id, str([1.0] + [0.0] * 1023)),
    )

    before = inspector.list_memories(connection, authority, after=None)
    assert [(item["unit_id"], item["kind"]) for item in before["items"]] == [("fact", "fact")]
    assert before["items"][0]["citations"][0]["source_id"] == "source"
    repository.delete(
        connection,
        authority,
        source_id="source",
        resource_only=False,
        operation_id="cleanup",
        work_unit_id="cleanup-work",
        attempts_remaining=2,
    )
    assert inspector.list_memories(connection, authority, after=None)["items"] == []


def test_inspector_pages_by_message_time_across_a_tie_and_late_indexing(source_database):
    connection, authority = source_database
    SourceRepository().accept(connection, authority, command())
    connection.execute(
        "UPDATE users SET index_generation_id='generation' WHERE tenant_id=%s AND user_id=%s",
        (authority.tenant_id, authority.user_id),
    )
    connection.execute(
        "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,"
        "locator,normalized_text,generation_id,visible_from) "
        "VALUES (%s,%s,'passage','evidence1',1,'{}','Supported text','generation',1)",
        (authority.tenant_id, authority.user_id),
    )
    times = [
        ("z-old", "2026-01-01T00:00:00Z", "2026-01-05T00:00:00Z"),
        ("a-middle", "2026-01-02T00:00:00Z", "2026-01-04T00:00:00Z"),
        ("b-middle", "2026-01-02T00:00:00Z", "2026-01-02T10:00:00Z"),
        ("m-new", "2026-01-03T00:00:00Z", "2026-01-03T10:00:00Z"),
    ]
    vector = str([1.0] + [0.0] * 1023)
    for memory_id, mentioned_at, created_at in times:
        connection.execute(
            "INSERT INTO memories(tenant_id,user_id,memory_id,canonical_claim,"
            "assertion_kind,generation_id,visible_from) "
            "VALUES (%s,%s,%s,'Supported text','stated','generation',1)",
            (authority.tenant_id, authority.user_id, memory_id),
        )
        connection.execute(
            "INSERT INTO support(tenant_id,user_id,memory_id,evidence_id,passage_id,"
            "support_kind,span) VALUES (%s,%s,%s,'evidence1','passage','exact','{}')",
            (authority.tenant_id, authority.user_id, memory_id),
        )
        connection.execute(
            "INSERT INTO search_units(tenant_id,user_id,unit_id,source_id,source_version,"
            "evidence_id,memory_id,kind,origin,content_text,generation_id,embedding,"
            "lexical_text,locator,mentioned_at,created_at) "
            "VALUES (%s,%s,%s,'source',1,'evidence1',%s,"
            "'fact','memory','Supported text','generation',%s::vector,'Supported text',"
            "'{}',%s,%s)",
            (
                authority.tenant_id,
                authority.user_id,
                memory_id,
                memory_id,
                vector,
                mentioned_at,
                created_at,
            ),
        )

    inspector = SourceInspector()
    first = inspector.list_memories(connection, authority, after=None, limit=2)
    assert [item["unit_id"] for item in first["items"]] == ["m-new", "b-middle"]
    assert first["next_after"] == "b-middle" and first["next_offset"] == 2
    second = inspector.list_memories(connection, authority, after=first["next_after"], limit=2)
    offset = inspector.list_memories(connection, authority, after=None, limit=2, offset=2)
    assert [item["unit_id"] for item in second["items"]] == ["a-middle", "z-old"]
    assert second["items"] == offset["items"]
    assert second["next_after"] is offset["next_offset"] is None
    assert first["updated_at"] == second["updated_at"] == second["items"][-1]["created_at"]


def document_command(version=1, **changes):
    return command(
        version,
        input_role="evidence_resource",
        resource_type="evidence",
        learning_eligible=False,
        operation_kind="index_resource",
        **changes,
    )


def test_resource_detail_orders_text_blocks_numerically_before_limit(source_database, monkeypatch):
    connection, authority = source_database
    SourceRepository().accept(connection, authority, document_command())
    for passage_id, block in (("a", "text:10"), ("b", "text:2"), ("c", "text:0")):
        connection.execute(
            "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,"
            "locator,normalized_text,generation_id,visible_from) "
            "VALUES (%s,%s,%s,'evidence1',1,jsonb_build_object('block',%s::text),"
            "%s,'generation',1)",
            (authority.tenant_id, authority.user_id, passage_id, block, block),
        )
    monkeypatch.setattr("oam.db.inspection.RESOURCE_PASSAGE_LIMIT", 2)
    detail = SourceInspector().get_resource(connection, authority, "source")
    assert [row["text"] for row in detail["passages"]] == ["text:0", "text:2"]
    assert detail["passages_truncated"]
    listing = SourceInspector().list_resources(connection, authority, after=None, query="text:2")
    assert listing["items"][0]["passage_count"] == 3


def test_inspector_lists_resources_by_first_added_time_across_pages(source_database, monkeypatch):
    connection, authority = source_database
    repository = SourceRepository()
    for resource_id, added_at in (
        ("z-old", "2026-01-01T00:00:00Z"),
        ("a-tied", "2026-01-02T00:00:00Z"),
        ("b-new", "2026-01-03T00:00:00Z"),
        ("m-tied", "2026-01-02T00:00:00Z"),
    ):
        repository.accept(
            connection,
            authority,
            document_command(
                source_id=resource_id,
                evidence_id=f"evidence-{resource_id}",
                operation_id=f"operation-{resource_id}",
                idempotency_key=f"request-{resource_id}",
                work_unit_id=f"work-{resource_id}",
            ),
        )
        connection.execute(
            "UPDATE sources SET created_at=%s WHERE tenant_id=%s AND user_id=%s AND source_id=%s",
            (added_at, authority.tenant_id, authority.user_id, resource_id),
        )
    repository.accept(
        connection,
        authority,
        document_command(2, source_id="z-old", expected_active_version=1),
    )
    connection.execute(
        "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,source_id,"
        "source_version,kind,schema_version,status) "
        "VALUES (%s,%s,'late-retry','writer','z-old',1,'index_resource',1,'cancelled')",
        (authority.tenant_id, authority.user_id),
    )
    monkeypatch.setattr("oam.db.inspection.INSPECTION_PAGE_SIZE", 2)
    inspector = SourceInspector()

    first = inspector.list_resources(connection, authority, after=None)
    assert first["total"] == 4
    assert [item["resource_id"] for item in first["items"]] == ["b-new", "m-tied"]
    assert first["next_after"] == "m-tied"
    second = inspector.list_resources(connection, authority, after=first["next_after"])
    assert [(item["resource_id"], item["active_version"]) for item in second["items"]] == [
        ("a-tied", 1),
        ("z-old", 2),
    ]
    assert second["next_after"] is None
    assert second["items"][1]["added_at"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert second["items"][1]["passage_count"] == 0
    assert second["items"][1]["operation_id"] == "operation2"
    cancelled = inspector.list_resources(connection, authority, after=None, status="cancelled")
    assert cancelled["items"] == []
    assert cancelled["total"] == 0
    assert cancelled["updated_at"] == first["updated_at"]


def test_resource_filters_apply_before_cursor_pagination(source_database, monkeypatch):
    connection, authority = source_database
    repository = SourceRepository()
    for resource_id, media_type in (
        ("first", "text/plain"),
        ("paper", "application/pdf"),
        ("second", "text/csv"),
        ("recording", "audio/mpeg"),
        ("picture", "image/png"),
        ("letter", "application/msword"),
        ("retry", "text/html"),
    ):
        repository.accept(
            connection,
            authority,
            document_command(
                source_id=resource_id,
                media_type=media_type,
                title="Notes",
                labels=["project", "research"],
                evidence_id=f"evidence-{resource_id}",
                operation_id=f"operation-{resource_id}",
                idempotency_key=f"request-{resource_id}",
                work_unit_id=f"work-{resource_id}",
            ),
        )
    connection.execute(
        "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,source_id,"
        "source_version,kind,schema_version,status) "
        "VALUES (%s,%s,'retry-2','writer','retry',1,'index_resource',1,'running')",
        (authority.tenant_id, authority.user_id),
    )
    monkeypatch.setattr("oam.db.inspection.INSPECTION_PAGE_SIZE", 1)
    inspector = SourceInspector()

    def page(file_type, status="accepted", after=None):
        return inspector.list_resources(
            connection,
            authority,
            after=after,
            labels=["project", "research"],
            query="notes",
            file_type=file_type,
            status=status,
        )

    first = page("text")
    assert [r["resource_id"] for r in first["items"]] == ["second"]
    assert first["next_after"] == "second"
    second = page("text", after=first["next_after"])
    assert first["total"] == second["total"] == 2
    assert [r["resource_id"] for r in second["items"]] == ["first"]
    assert second["next_after"] is None
    assert page("text", "running")["items"][0]["operation_id"] == "retry-2"
    for kind, expected in (
        ("pdf", "paper"),
        ("image", "picture"),
        ("audio", "recording"),
        ("other", "letter"),
    ):
        result = page(kind)
        assert [r["resource_id"] for r in result["items"]] == [expected]
        assert result["next_after"] is None


def test_labels_survive_revision_and_can_be_cleared(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    initial = document_command(
        labels=["work", "reading"],
    )
    repository.accept(connection, authority, initial)
    repository.accept(
        connection,
        authority,
        document_command(2, expected_active_version=1),
    )
    inspector = SourceInspector()
    assert inspector.list_resources(connection, authority, after=None)["items"][0]["labels"] == [
        "work",
        "reading",
    ]
    assert repository.set_resource_labels(connection, authority, "source", []) == []
    assert inspector.get_resource(connection, authority, "source")["labels"] == []


def test_label_update_rejects_non_document_source(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    repository.accept(connection, authority, command())
    with pytest.raises(SourceNotFound):
        repository.set_resource_labels(connection, authority, "source", ["work"])


def test_labels_filter_requires_all_labels(source_database):
    connection, authority = source_database
    SourceRepository().accept(
        connection,
        authority,
        document_command(
            labels=["work"],
        ),
    )
    inspector = SourceInspector()
    assert inspector.list_resources(connection, authority, after=None, labels=["work"])["items"]
    assert (
        inspector.list_resources(connection, authority, after=None, labels=["work", "other"])[
            "items"
        ]
        == []
    )
    assert (
        inspector.list_resources(connection, authority, after=None, query="missing")["items"] == []
    )


def test_content_filter_is_literal_and_ignores_withdrawn_passages(source_database):
    connection, authority = source_database
    SourceRepository().accept(
        connection,
        authority,
        document_command(),
    )
    connection.execute(
        "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,"
        "locator,normalized_text,generation_id,visible_from,visible_to) "
        "VALUES (%s,%s,'p','evidence1',1,'{}','Mixed 100%%_ literal','generation',1,NULL)",
        (authority.tenant_id, authority.user_id),
    )
    inspector = SourceInspector()
    assert inspector.list_resources(connection, authority, after=None, query="mixed 100%_")["items"]
    assert inspector.list_resources(connection, authority, after=None, query="p")["items"]
    assert inspector.list_resources(connection, authority, after=None, query="P")["items"] == []
    assert inspector.list_resources(connection, authority, after=None, query="100__")["items"] == []
    connection.execute(
        "UPDATE passages SET visible_to=2 WHERE tenant_id=%s", (authority.tenant_id,)
    )
    assert inspector.list_resources(connection, authority, after=None, query="mixed")["items"] == []
    assert (
        inspector.list_resources(connection, authority, after=None)["items"][0]["passage_count"]
        == 0
    )


@pytest.mark.parametrize(
    ("old_query", "current_query"),
    [("first DISPLAY", "revised DISPLAY"), ("old file", "LATEST %_.pdf")],
)
def test_resource_filter_matches_current_title_and_filename_before_indexing(
    source_database, old_query, current_query
):
    connection, authority = source_database
    repository = SourceRepository()
    repository.accept(
        connection,
        authority,
        document_command(
            title="First display title",
            labels=["research"],
            content_text=json.dumps({"filename": "Old File.pdf"}),
        ),
    )
    inspector = SourceInspector()
    assert inspector.list_resources(connection, authority, after=None, query=old_query)["items"]

    repository.accept(
        connection,
        authority,
        document_command(
            2,
            expected_active_version=1,
            content_text=json.dumps({"filename": "Latest %_.PDF"}),
        ),
    )
    repository.set_resource_title(connection, authority, "source", "Revised display title")

    connection.execute(
        "INSERT INTO evidence(tenant_id,user_id,evidence_id,source_id,source_version,"
        "accepted_seq,content_text,status) SELECT tenant_id,user_id,'derived','source',2,"
        "accepted_seq,%s,'active' FROM evidence WHERE tenant_id=%s AND evidence_id='evidence2'",
        ('{"filename":"Decoy.pdf"}', authority.tenant_id),
    )
    connection.execute(
        "INSERT INTO passages(tenant_id,user_id,passage_id,evidence_id,parse_revision,"
        "locator,normalized_text,generation_id,visible_from) "
        "VALUES (%s,%s,'passage-2','derived',1,'{}','Published text','generation',2)",
        (authority.tenant_id, authority.user_id),
    )
    matches = inspector.list_resources(
        connection, authority, after=None, labels=["research"], query=current_query
    )["items"]
    assert [(item["resource_id"], item["active_version"]) for item in matches] == [("source", 2)]
    assert not inspector.list_resources(connection, authority, after=None, query=old_query)["items"]
    assert not inspector.list_resources(connection, authority, after=None, query="Decoy.pdf")[
        "items"
    ]
    assert (
        inspector.list_resources(
            connection, authority, after=None, labels=["unrelated"], query=current_query
        )["items"]
        == []
    )


@pytest.mark.parametrize("metadata", [None, "unstructured metadata"])
def test_content_filter_handles_unindexed_documents_without_filename(source_database, metadata):
    connection, authority = source_database
    SourceRepository().accept(
        connection,
        authority,
        document_command(content_text=metadata),
    )
    for query in (None, "", "   "):
        assert SourceInspector().list_resources(connection, authority, after=None, query=query)[
            "items"
        ]
    assert not SourceInspector().list_resources(connection, authority, after=None, query="missing")[
        "items"
    ]


def test_label_update_rejects_missing_capability_and_other_user(source_database):
    connection, authority = source_database
    repository = SourceRepository()
    repository.accept(connection, authority, document_command(labels=["original"]))
    with pytest.raises(PermissionError):
        repository.set_resource_labels(
            connection,
            replace(authority, capabilities=frozenset({"memory:read"})),
            "source",
            ["changed"],
        )
    with pytest.raises(SourceNotFound):
        repository.set_resource_labels(
            connection, replace(authority, user_id="other"), "source", ["changed"]
        )
    assert SourceInspector().get_resource(connection, authority, "source")["labels"] == ["original"]
