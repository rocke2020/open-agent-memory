"""One optional host citation report per final recall trace."""

from collections import Counter

from oam.auth.credentials import AuthorizedUser
from oam.db.context import bind_user
from oam.db.eligibility import ELIGIBLE_UNITS_CANDIDATE
from oam.db.sources import IdempotencyConflict
from oam.debug.traces import TraceNotFound, visible_trace_previews
from oam.profiles.inputs import PROFILE_UNIT_FILTER
from oam.profiles.selection import MIN_CITED_TRACES

# Recheck policy using just the recorded dependencies, even after the original
# answer context expires. Never load the query, rendered context or item bodies.
_TRACE_DEPENDENCIES = """
jsonb_strip_nulls(jsonb_build_object(
    'arms', decisions->'arms', 'resource_rerank_ids', decisions->'resource_rerank_ids',
    'ranked_page_unit_ids', decisions->'ranked_page_unit_ids')),
jsonb_build_object('items', ARRAY(
    SELECT jsonb_build_object('unit_id', item->'unit_id', 'paths', COALESCE(item->'paths','[]'))
    FROM jsonb_array_elements(content->'items') item))
"""


def record_citations(
    connection, authority: AuthorizedUser, trace_id: str, unit_ids: list[str], content_days: int
) -> dict:
    """Serialize with withdrawal and concurrent retries, using the trace's own lifetime."""
    key = (authority.tenant_id, authority.user_id)
    ids = sorted(set(unit_ids))
    with connection.transaction():
        bind_user(connection.cursor(), authority)
        owner = connection.execute(
            "SELECT index_generation_id FROM users WHERE tenant_id=%s AND user_id=%s "
            "AND state='active' FOR SHARE",
            key,
        ).fetchone()
        if not owner:
            raise TraceNotFound(trace_id)
        trace = connection.execute(
            "SELECT decisions->'result_ids', decisions->'citation_report'->'unit_ids', "
            "created_at >= clock_timestamp() - %s * interval '1 day', "
            f"{_TRACE_DEPENDENCIES} "
            "FROM traces WHERE tenant_id=%s AND user_id=%s AND trace_id=%s AND generation_id=%s "
            "AND content IS NOT NULL AND expires_at>clock_timestamp() FOR UPDATE",
            (content_days, *key, trace_id, owner[0]),
        ).fetchone()
        if not trace or not set(ids).issubset(trace[0] or ()):
            raise TraceNotFound(trace_id)
        _, previous, readable, decisions, result = trace
        if previous is None and not readable:
            raise TraceNotFound(trace_id)
        if visible_trace_previews(connection, [(decisions, result)])[0] is None:
            raise TraceNotFound(trace_id)
        eligible = connection.execute(
            f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS_CANDIDATE}) "
            f"SELECT count(*) FROM eligible u WHERE {PROFILE_UNIT_FILTER} "
            "AND generation_id=%s AND unit_id=ANY(%s)",
            (owner[0], ids),
        ).fetchone()[0]
        if eligible != len(ids):
            raise TraceNotFound(trace_id)
        if previous is None:
            connection.execute(
                "UPDATE traces SET decisions=decisions || jsonb_build_object('citation_report',"
                "jsonb_build_object('unit_ids',%s::text[],'used_at',clock_timestamp())) "
                "WHERE tenant_id=%s AND user_id=%s AND trace_id=%s",
                (ids, *key, trace_id),
            )
        elif previous != ids:
            raise IdempotencyConflict(trace_id)
    return {"status": "recorded", "credited_units": len(ids)}


def citation_counts(connection, authority: AuthorizedUser, generation: str) -> dict[str, int]:
    """Single uses cannot win or block a replacement. Omit them before loading an extra unit."""
    rows = connection.execute(
        f"SELECT decisions->'citation_report'->'unit_ids', {_TRACE_DEPENDENCIES} "
        "FROM traces WHERE tenant_id=%s AND user_id=%s AND generation_id=%s "
        "AND expires_at>statement_timestamp() AND decisions ? 'citation_report' "
        "AND content IS NOT NULL",
        (authority.tenant_id, authority.user_id, generation),
    ).fetchall()
    visibility = visible_trace_previews(connection, [(d, r) for _, d, r in rows])
    counts: Counter[str] = Counter()
    for (ids, _, _), visible in zip(rows, visibility, strict=True):
        if visible is not None:
            counts.update(ids)
    return {unit: count for unit, count in counts.items() if count >= MIN_CITED_TRACES}
