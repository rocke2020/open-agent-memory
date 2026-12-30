"""Inspect links and collection counts over eligible memory units."""

from psycopg.rows import dict_row

from oam.db.eligibility import ELIGIBLE_UNITS, ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS
from oam.db.entity_eligibility import (
    ENTITY_PROJECTIONS_FROM_FILTERED_FACTS,
    ENTITY_PROJECTIONS_FROM_SEED_ENTITIES,
)
from oam.db.inspection import RESOURCE_ORIGINAL_VERSION, SourceInspector

EDGE_LIMIT = 2000

_RESOURCE_COUNT = f"""
    (SELECT count(*) FROM sources s JOIN source_versions v ON
        (v.tenant_id,v.user_id,v.source_id,v.source_version)=
        (s.tenant_id,s.user_id,s.source_id,s.active_version)
     WHERE s.tenant_id=current_setting('oam.tenant_id',true)
       AND s.user_id=current_setting('oam.user_id',true)
       AND s.status='active' AND v.status='active'
       AND s.input_role='evidence_resource'
       AND {RESOURCE_ORIGINAL_VERSION}) AS resource_count
"""

_STORED_EDGES = """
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
"""

_ENTITY_EDGES = """
            SELECT a.unit_id,b.unit_id,'entity'
            FROM memberships a JOIN memberships b
                USING(tenant_id,user_id,entity_id,generation_id)
            JOIN selected sa ON (sa.tenant_id,sa.user_id,sa.unit_id)=
                                (a.tenant_id,a.user_id,a.unit_id)
            JOIN selected sb ON (sb.tenant_id,sb.user_id,sb.unit_id)=
                                (b.tenant_id,b.user_id,b.unit_id)
            WHERE a.unit_id<b.unit_id
"""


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
        + f", raw_edges AS ({_STORED_EDGES} UNION {_ENTITY_EDGES})"
        + """
        SELECT DISTINCT source,target,kind FROM raw_edges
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


def _full_stats_query() -> str:
    return (
        f"WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS}),"
        "selected AS MATERIALIZED (SELECT * FROM eligible WHERE kind IN ('fact','insight')),"
        "filtered AS MATERIALIZED (SELECT * FROM selected WHERE kind='fact')"
        + ENTITY_PROJECTIONS_FROM_FILTERED_FACTS
        + f", stored_edges AS ({_STORED_EDGES})"
        # Every unit belongs to one group of identical entity memberships.
        # Count pairs of overlapping groups once, even if they share several entities.
        + f"""
        , entity_sets AS (
            SELECT tenant_id,user_id,generation_id,unit_id,
                   array_agg(DISTINCT entity_id ORDER BY entity_id) AS entities
            FROM memberships
            GROUP BY tenant_id,user_id,generation_id,unit_id
        ), entity_groups AS (
            SELECT tenant_id,user_id,generation_id,entities,count(*) AS units
            FROM entity_sets
            GROUP BY tenant_id,user_id,generation_id,entities
        ), entity_count AS (
            SELECT COALESCE(sum(CASE WHEN a.entities=b.entities THEN a.units*(a.units-1)/2
                                    ELSE a.units*b.units END),0) AS pairs
            FROM entity_groups a JOIN entity_groups b USING(tenant_id,user_id,generation_id)
            WHERE a.entities<=b.entities AND a.entities&&b.entities
        )
        SELECT
            {_RESOURCE_COUNT},
            (SELECT jsonb_build_object(
                'fact',count(*) FILTER (WHERE m.category='fact'),
                'preference',count(*) FILTER (WHERE m.category='preference'),
                'experience',count(*) FILTER (WHERE m.category='experience'))
             FROM filtered f JOIN memories m USING(tenant_id,user_id,memory_id))
                AS memory_categories,
            (SELECT jsonb_build_object(
                'semantic',count(*) FILTER (WHERE kind='semantic'),
                'temporal',count(*) FILTER (WHERE kind='temporal'),
                'entity',(SELECT pairs FROM entity_count),
                'causal',count(*) FILTER (WHERE kind='causal'))
             FROM stored_edges WHERE source<>target) AS link_types
        """
    )


def memory_stats(connection, authority, *, enable_causal: bool, count_only: bool = False) -> dict:
    """Use the same read and policy checks for the picker and full Home statistics."""
    query = (
        f"SELECT count(*) AS memory_count, {_RESOURCE_COUNT} "
        f"FROM ({ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS}) eligible WHERE kind='fact'"
        if count_only
        else _full_stats_query()
    )
    with connection.transaction():
        epoch = SourceInspector._admit(connection, authority)
        with connection.cursor(row_factory=dict_row) as cursor:
            cursor.execute(query, None if count_only else {"causal": enable_causal})
            result = cursor.fetchone()
        SourceInspector._check_policy(connection, authority, epoch)
    return result
