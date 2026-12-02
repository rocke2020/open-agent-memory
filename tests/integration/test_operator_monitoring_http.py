"""The admin monitoring function exposes bounded counts and safe receipt usage."""

import pytest
from psycopg import connect
from psycopg.types.json import Jsonb
from test_core_http import core_database as core_database

pytestmark = pytest.mark.integration


def test_monitoring_function_crosses_rls_only_for_sanitized_metadata(core_database):
    dsn, tenant, _ = core_database
    with connect(dsn) as connection:
        for user in ("alice", "bob"):
            connection.execute(
                "INSERT INTO users(tenant_id,user_id,subject,namespace,lifetime,state) "
                "VALUES (%s,%s,%s,'personal','persistent','active')",
                (tenant, user, user),
            )
            connection.execute(
                "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,kind,"
                "schema_version,status,stage_state) VALUES (%s,%s,%s,'admin',"
                "'index_interaction',1,'succeeded',%s)",
                (
                    tenant,
                    user,
                    f"private-{user}",
                    Jsonb(
                        {
                            "usage": {
                                "input_tokens": 11,
                                "output_tokens": None,
                                "coverage": "partial",
                                "prompt": "private prompt",
                            },
                            "embedding_usage": {"input_tokens": 7, "total_tokens": "secret"},
                            "source_id": "private-source",
                        }
                    ),
                ),
            )
        for index, (status, offset, lease) in enumerate(
            (
                ("queued", -20, None),
                ("retry_wait", -10, None),
                ("queued", 90, None),
                ("running", 0, 90),
                ("running", 0, -10),
                ("succeeded", 0, None),
            )
        ):
            connection.execute(
                "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,"
                "stage,input_digest,generation_id,status,available_at,lease_expires_at,"
                "attempts_remaining) VALUES (%s,'alice',%s,'private-alice','index_source',"
                "%s,'generation',%s,clock_timestamp() + %s * interval '1 second',"
                "clock_timestamp() + %s * interval '1 second',1)",
                (tenant, f"work-{index}", bytes([index]) * 32, status, offset, lease),
            )
        connection.execute("SET ROLE oam_api")
        assert connection.execute("SELECT count(*) FROM operations").fetchone()[0] == 0
        result = connection.execute("SELECT oam_operator_monitoring()").fetchone()[0]
        queue = result["queue"]
        assert {key: queue[key] for key in ("ready", "scheduled", "running", "expired_leases")} == {
            "ready": 2,
            "scheduled": 1,
            "running": 1,
            "expired_leases": 1,
        }
        assert 20 <= queue["oldest_ready_seconds"] < 30
        assert queue["sampled"] == 5 and queue["has_more"] is False
        assert len(result["recent_operations"]) == 2
        for operation in result["recent_operations"]:
            assert set(operation) == {
                "kind",
                "status",
                "created_at",
                "updated_at",
                "usage",
                "embedding_usage",
            }
            assert operation["usage"] == {
                "input_tokens": 11,
                "output_tokens": None,
                "coverage": "partial",
            }
            assert operation["embedding_usage"] == {"input_tokens": 7}
        assert "private" not in str(result)
        connection.execute("RESET ROLE")
        connection.execute(
            "INSERT INTO work_units(tenant_id,user_id,work_unit_id,operation_id,stage,"
            "chunk_group_id,input_digest,generation_id,status,available_at,attempts_remaining) "
            "SELECT %s,'bob','bulk-'||n,'private-bob','index_source',n::text,%s,'generation',"
            "'queued',clock_timestamp()-interval '1 hour',1 FROM generate_series(1,10001) n",
            (tenant, bytes(32)),
        )
        connection.execute(
            "INSERT INTO operations(tenant_id,user_id,operation_id,principal_id,kind,"
            "schema_version,status) SELECT %s,'bob','recent-'||n,'admin','index_interaction',"
            "1,'succeeded' FROM generate_series(1,22) n",
            (tenant,),
        )
        connection.execute("SET ROLE oam_api")
        bounded = connection.execute("SELECT oam_operator_monitoring()").fetchone()[0]
        assert bounded["queue"]["sampled"] == bounded["queue"]["limit"] == 10000
        assert bounded["queue"]["ready"] == 10000
        assert bounded["queue"]["has_more"] is True
        assert len(bounded["recent_operations"]) == 20
