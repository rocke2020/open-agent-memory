"""Only deployment operators can read sanitized background-work monitoring."""

from pathlib import Path
from unittest.mock import MagicMock

import httpx
import psycopg
import pytest

from oam.api.app import create_app
from oam.api.runtime import DatabaseRuntime

ROOT = Path(__file__).parents[2]
PATH = "/v1/operator/monitoring"
SECRET = "synthetic-operator-credential-123456789"


@pytest.mark.parametrize("designated", [False, True])
async def test_monitoring_requires_the_provisioned_active_administrator(
    monkeypatch, tmp_path, designated
):
    config = tmp_path / "config.yaml"
    config.write_text(
        "auth:\n  memory_settings_administrator: {tenant_id: tenant, credential_id: admin}\n"
        if designated
        else "{}\n"
    )
    monkeypatch.delenv("OAM_ROOT_API_KEY", raising=False)
    monkeypatch.delenv("OAM_OPERATOR_API_KEY", raising=False)
    if not designated:
        monkeypatch.setenv("OAM_OPERATOR_API_KEY", SECRET)
    runtime = MagicMock(spec=DatabaseRuntime)
    runtime.capacity = None
    runtime.has_active_administrator.side_effect = lambda secret, _: secret == SECRET
    connection = runtime.pool.connection.return_value.__enter__.return_value
    payload = {
        "observed_at": "2026-12-03T10:00:00Z",
        "queue": {"ready": 2, "scheduled": 3, "running": 1},
        "recent_operations": [],
    }
    connection.execute.return_value.fetchone.return_value = (payload,)
    app = create_app(config, runtime=runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for authorization in (None, "Bearer ordinary-user"):
            headers = {"Authorization": authorization} if authorization else {}
            denied = await client.get(PATH, headers=headers)
            assert denied.status_code == 401
            assert denied.headers.get("cache-control") == "no-store"
        connection.execute.assert_not_called()
        result = await client.get(PATH, headers={"Authorization": f"Bearer {SECRET}"})
        assert result.status_code == 200, result.text
        assert result.json() == payload
        assert result.headers["cache-control"] == "no-store"
        assert connection.execute.call_count == 2
        connection.execute.side_effect = psycopg.OperationalError("private database details")
        unavailable = await client.get(PATH, headers={"Authorization": f"Bearer {SECRET}"})
        assert unavailable.status_code == 503
        assert unavailable.json() == {
            "detail": {"code": "MonitoringUnavailable", "retryable": True}
        }
        assert unavailable.headers["cache-control"] == "no-store"
        assert unavailable.headers["retry-after"] == "1"
        if designated:
            attempted = connection.execute.call_count
            runtime.has_active_administrator.return_value = False
            runtime.has_active_administrator.side_effect = None
            revoked = await client.get(PATH, headers={"Authorization": f"Bearer {SECRET}"})
            assert revoked.status_code == 401
            assert connection.execute.call_count == attempted
