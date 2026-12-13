from contextlib import nullcontext
from unittest.mock import MagicMock, patch

from oam.db.inspection_memory_links import EDGE_LIMIT, memory_links


def test_bounded_edges_and_policy_check():
    connection = MagicMock()
    connection.transaction.return_value = nullcontext()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [dict(source="a", target="b", kind="semantic")] * (
        EDGE_LIMIT + 1
    )
    with patch("oam.db.inspection_memory_links.SourceInspector") as inspector:
        result = memory_links(connection, object(), unit_ids=["a", "b"], enable_causal=False)
    assert len(result["edges"]) == EDGE_LIMIT
    assert result["truncated"] is True
    query, params = cursor.execute.call_args.args
    assert params["causal"] is False
    assert params["limit"] == EDGE_LIMIT + 1
    assert "JOIN selected a" in query and "JOIN selected b" in query
    assert "l.kind='caused_by' AND %(causal)s" in query
    assert "ORDER BY source,target,kind" in query
    inspector._check_policy.assert_called_once()


def test_rejects_oversized_input_before_query():
    connection = MagicMock()
    import pytest

    with pytest.raises(ValueError):
        memory_links(connection, object(), unit_ids=["x"] * 201, enable_causal=True)
    connection.cursor.assert_not_called()


def test_ids_must_be_nonblank_and_bounded():
    import pytest
    from pydantic import ValidationError

    from oam.api.app import MemoryLinksRequest

    for ids in [[""], ["x" * 513]]:
        with pytest.raises(ValidationError):
            MemoryLinksRequest(unit_ids=ids)


async def test_route_forwards_actor_and_rejects_large_body(tmp_path):
    from types import SimpleNamespace

    import httpx

    from oam.api.app import create_app

    calls = []

    def links(actor, user_id, **kwargs):
        calls.append((actor, user_id, kwargs))
        return {"edges": [], "truncated": False}

    config = tmp_path / "api.yaml"
    config.write_text(
        "auth:\n  mode: api_key\n"
        "worker:\n  embedded_enabled: false\napi:\n  max_request_bytes: 1024\n"
    )
    app = create_app(config, runtime=SimpleNamespace(memory_links=links))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"Authorization": "Bearer synthetic-user-key"},
    ) as client:
        response = await client.post("/v1/users/alice/memory-links", json={"unit_ids": ["u1"]})
        assert response.status_code == 200
        assert calls[0][1:] == ("alice", {"unit_ids": ["u1"]})
        assert calls[0][0] == "synthetic-user-key"
        response = await client.post("/v1/users/alice/memory-links", content=b"x" * 2048)
        assert response.status_code == 413
        assert len(calls) == 1
