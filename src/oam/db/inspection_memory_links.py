"""Bounded induced graph over stored links and eligible entity memberships."""

from psycopg.rows import dict_row

from oam.db.eligibility import ELIGIBLE_UNITS
from oam.db.entity_eligibility import ENTITY_PROJECTIONS_FROM_SEED_ENTITIES
from oam.db.inspection import SourceInspector

EDGE_LIMIT = 2000


def memory_links(connection, authority, *, unit_ids: list[str], enable_causal: bool) -> dict:
    if len(unit_ids) > 200:
        raise ValueError("at most 200 unit IDs are allowed")
    query = (
        f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS}),"
        "selected AS MATERIALIZED (SELECT * FROM eligible WHERE unit_id=ANY(%(ids)s) "
        "AND kind IN ('fact','insight')),"
        "filtered AS MATERIALIZED (SELECT * FROM eligible WHERE kind='fact'),"
        "seeds AS MATERIALIZED (SELECT * FROM selected WHERE kind='fact')"
        + ENTITY_PROJECTIONS_FROM_SEED_ENTITIES
        + """
        , raw_edges AS (
            SELECT l.source_id AS source,l.target_id AS target,
                   CASE WHEN l.kind='caused_by' THEN 'causal' ELSE 'semantic' END AS kind
            FROM unit_links l
            JOIN selected a ON (a.tenant_id,a.user_id,a.unit_id)=
                               (l.tenant_id,l.user_id,l.source_id)
            JOIN selected b ON (b.tenant_id,b.user_id,b.unit_id)=
                               (l.tenant_id,l.user_id,l.target_id)
            WHERE l.kind='semantic' OR (l.kind='caused_by' AND %(causal)s)
            UNION
            SELECT least(t.left_id,t.right_id),greatest(t.left_id,t.right_id),'temporal'
            FROM temporal_links t
            JOIN selected a ON (a.tenant_id,a.user_id,a.unit_id)=
                               (t.tenant_id,t.user_id,t.left_id)
            JOIN selected b ON (b.tenant_id,b.user_id,b.unit_id)=
                               (t.tenant_id,t.user_id,t.right_id)
            UNION
            SELECT a.unit_id,b.unit_id,'entity'
            FROM memberships a JOIN memberships b
                USING(tenant_id,user_id,entity_id,generation_id)
            JOIN selected sa ON (sa.tenant_id,sa.user_id,sa.unit_id)=
                                (a.tenant_id,a.user_id,a.unit_id)
            JOIN selected sb ON (sb.tenant_id,sb.user_id,sb.unit_id)=
                                (b.tenant_id,b.user_id,b.unit_id)
            WHERE a.unit_id<b.unit_id
        ) SELECT DISTINCT source,target,kind FROM raw_edges
          WHERE source<>target ORDER BY source,target,kind LIMIT %(limit)s
        """
    )
    with connection.transaction():
        epoch = SourceInspector._admit(connection, authority)
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                query, {"ids": unit_ids, "causal": enable_causal, "limit": EDGE_LIMIT + 1}
            )
            rows = cursor.fetchall()
        SourceInspector._check_policy(connection, authority, epoch)
    return {"edges": rows[:EDGE_LIMIT], "truncated": len(rows) > EDGE_LIMIT}
