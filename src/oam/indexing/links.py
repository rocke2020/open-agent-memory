"""Bounded semantic proposals and fenced fact-link publication."""

from __future__ import annotations

from collections.abc import Sequence

from psycopg.pq import TransactionStatus

from oam.auth.credentials import AuthorizedUser
from oam.config import OAMConfig
from oam.db.ann import ann_distance, configure_ann
from oam.db.context import bind_user
from oam.db.eligibility import ELIGIBLE_UNITS_CANDIDATE
from oam.indexing.store import StaleIndexWork

SEMANTIC_LINK_RECIPE = "oam-semantic-links-v1"
SEMANTIC_SEED_BATCH_SIZE = 1000


def _seeds(columns: str = "") -> str:
    return f"""
WITH eligible AS NOT MATERIALIZED ({ELIGIBLE_UNITS_CANDIDATE}),
seeds AS MATERIALIZED (
    SELECT tenant_id,user_id,unit_id{columns} FROM eligible
    WHERE tenant_id=%(tenant)s AND user_id=%(user)s
      AND kind='fact' AND generation_id=%(generation)s
      AND unit_id=ANY(%(ids)s)
)
"""


_CANDIDATE = """
candidate.tenant_id=%(tenant)s AND candidate.user_id=%(user)s
AND candidate.kind='fact' AND candidate.generation_id=%(generation)s
AND candidate.unit_id<>seed.unit_id
AND (SELECT true FROM eligible qualified WHERE
     (qualified.tenant_id,qualified.user_id,qualified.unit_id)=
     (candidate.tenant_id,candidate.user_id,candidate.unit_id)) IS TRUE
"""


def _semantic_proposals(config: OAMConfig) -> str:
    distance = ann_distance(config, "candidate.embedding", "seed.embedding")
    return (
        _seeds(",embedding")
        + f"""
    SELECT seed.unit_id,target.unit_id,target.weight
    FROM seeds seed
    CROSS JOIN LATERAL (
        WITH neighbors AS MATERIALIZED (
            SELECT candidate.unit_id,{distance} AS distance
            FROM search_units candidate
            WHERE {_CANDIDATE}
              AND NOT EXISTS (
                  SELECT 1 FROM unit_links prior
                  WHERE prior.tenant_id=seed.tenant_id AND prior.user_id=seed.user_id
                    AND prior.source_id=seed.unit_id AND prior.target_id=candidate.unit_id
                    AND prior.kind='semantic'
              )
            ORDER BY {distance}
            LIMIT %(semantic_neighbors)s
        )
        SELECT unit_id,1-distance AS weight FROM neighbors
        WHERE 1-distance>0 AND 1-distance>=%(similarity)s
        ORDER BY distance,unit_id
    ) target
    ORDER BY seed.unit_id,target.weight DESC,target.unit_id
"""
    )


_TEMPORAL_INSERT = """
, inserted AS (
    INSERT INTO temporal_links(tenant_id,user_id,time_basis,left_id,right_id,
                              left_annotation_id,right_annotation_id,gap_seconds,weight)
    SELECT tenant_id,user_id,%(basis)s,LEAST(source_id,target_id),GREATEST(source_id,target_id),
           CASE WHEN source_id<target_id THEN source_annotation ELSE target_annotation END,
           CASE WHEN source_id<target_id THEN target_annotation ELSE source_annotation END,
           gap,1-gap/%(horizon)s
    FROM proposals
    ON CONFLICT DO NOTHING
    RETURNING 1
)
SELECT count(*) FROM inserted
"""

_INTERVAL = (
    _seeds()
    + f"""
, proposals AS (
    SELECT seed.tenant_id,seed.user_id,seed.unit_id AS source_id,
           target.unit_id AS target_id,target.source_annotation,target.target_annotation,target.gap
    FROM seeds seed
    CROSS JOIN LATERAL (
        WITH witnesses AS (
            SELECT DISTINCT ON (target_time.unit_id)
                   target_time.unit_id,source_time.annotation_id AS source_annotation,
                   target_time.annotation_id AS target_annotation,
                   GREATEST(0,
                       EXTRACT(EPOCH FROM
                           lower(target_time.time_span)-upper(source_time.time_span)),
                       EXTRACT(EPOCH FROM
                           lower(source_time.time_span)-upper(target_time.time_span))
                   )::double precision AS gap
            FROM unit_times source_time
            JOIN unit_times target_time
              ON target_time.tenant_id=source_time.tenant_id
             AND target_time.user_id=source_time.user_id
             AND target_time.role=source_time.role
             AND target_time.unit_id<>source_time.unit_id
             AND target_time.time_span && tstzrange(
                 lower(source_time.time_span)-%(horizon)s*interval '1 second',
                 upper(source_time.time_span)+%(horizon)s*interval '1 second','[]')
            WHERE source_time.tenant_id=seed.tenant_id AND source_time.user_id=seed.user_id
              AND source_time.unit_id=seed.unit_id AND source_time.role=%(role)s
            ORDER BY target_time.unit_id,gap,
                     CASE WHEN seed.unit_id<target_time.unit_id
                          THEN source_time.annotation_id ELSE target_time.annotation_id END,
                     CASE WHEN seed.unit_id<target_time.unit_id
                          THEN target_time.annotation_id ELSE source_time.annotation_id END
        )
        SELECT candidate.unit_id,witness.source_annotation,witness.target_annotation,witness.gap
        FROM witnesses witness JOIN search_units candidate ON
             (candidate.tenant_id,candidate.user_id,candidate.unit_id)=
             (seed.tenant_id,seed.user_id,witness.unit_id)
        WHERE {_CANDIDATE} AND witness.gap<%(horizon)s
        ORDER BY witness.gap,candidate.unit_id
        LIMIT %(temporal_neighbors)s
    ) target
)
"""
    + _TEMPORAL_INSERT
)

_POINT_COLUMNS = {
    "mentioned": "mentioned_at",
    "created": "source_created_at",
    "updated": "source_updated_at",
}


def _point_query(column: str) -> str:
    # Each side contributes at most k neighbors. Any omitted row already has
    # k nearer (or equal-gap, smaller-ID) rows on that side and cannot enter
    # the exact global top-k. Equal timestamps belong to the ascending side.
    probes = " UNION ALL ".join(
        f"""
        (SELECT candidate.unit_id,candidate.{column} AS instant
         FROM search_units candidate
         WHERE {_CANDIDATE}
           AND candidate.{column}{comparison}seed.{column}
           AND candidate.{column}>seed.{column}-%(horizon)s*interval '1 second'
           AND candidate.{column}<seed.{column}+%(horizon)s*interval '1 second'
         ORDER BY candidate.{column} {direction},candidate.unit_id
         LIMIT %(temporal_neighbors)s)
        """
        for comparison, direction in (("<", "DESC"), (">=", "ASC"))
    )
    return (
        _seeds(f",{column}")
        + f"""
    , proposals AS (
        SELECT seed.tenant_id,seed.user_id,seed.unit_id AS source_id,
               target.unit_id AS target_id,NULL::text AS source_annotation,
               NULL::text AS target_annotation,target.gap
        FROM seeds seed
        CROSS JOIN LATERAL (
            SELECT neighbor.unit_id,
                   abs(EXTRACT(EPOCH FROM
                       neighbor.instant-seed.{column}))::double precision AS gap
            FROM ({probes}) neighbor
            ORDER BY gap,neighbor.unit_id
            LIMIT %(temporal_neighbors)s
        ) target
        WHERE seed.{column} IS NOT NULL
    )
    """
        + _TEMPORAL_INSERT
    )


def build_temporal_links(
    connection,
    authority: AuthorizedUser,
    config: OAMConfig,
    generation_id: str,
    new_fact_ids: Sequence[str],
) -> dict[str, int | str]:
    """Propose links from newly published fact unit IDs; never commit or delete."""
    if connection.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("link construction requires the caller's publication transaction")
    if not generation_id or any(
        not isinstance(identity, str) or not identity for identity in new_fact_ids
    ):
        raise ValueError("link generation and fact identities must be nonempty strings")
    result: dict[str, int | str] = {
        "semantic_links": 0,
        "temporal_links": 0,
        "coverage": "complete",
    }
    if not new_fact_ids:
        return result
    parameters = {
        "tenant": authority.tenant_id,
        "user": authority.user_id,
        "generation": generation_id,
        "ids": sorted(set(new_fact_ids)),
        "similarity": config.index.semantic_link_min_similarity,
        "semantic_neighbors": config.index.semantic_link_max_neighbors,
        "temporal_neighbors": config.index.temporal_link_max_neighbors,
        "horizon": config.index.temporal_link_horizon_seconds,
    }
    with connection.cursor() as cursor:
        bind_user(cursor, authority)
        cursor.execute("SET LOCAL jit = off")
        temporal_count = 0
        cursor.execute(
            "SELECT coalesce(bool_or(t.role='event'),false),"
            "coalesce(bool_or(t.role='date_reference'),false),"
            "coalesce(bool_or(u.mentioned_at IS NOT NULL),false),"
            "coalesce(bool_or(u.source_created_at IS NOT NULL),false),"
            "coalesce(bool_or(u.source_updated_at IS NOT NULL),false) "
            "FROM search_units u LEFT JOIN unit_times t ON "
            "(t.tenant_id,t.user_id,t.unit_id)=(u.tenant_id,u.user_id,u.unit_id) "
            "WHERE u.tenant_id=%(tenant)s AND u.user_id=%(user)s "
            "AND u.unit_id=ANY(%(ids)s)",
            parameters,
        )
        available = cursor.fetchone()
        for enabled, (basis, role) in zip(
            available[:2],
            (("event", "event"), ("referenced", "date_reference")),
            strict=True,
        ):
            if enabled:
                cursor.execute(_INTERVAL, {**parameters, "basis": basis, "role": role})
                temporal_count += cursor.fetchone()[0]
        for enabled, (basis, column) in zip(available[2:], _POINT_COLUMNS.items(), strict=True):
            if enabled:
                cursor.execute(_point_query(column), {**parameters, "basis": basis})
                temporal_count += cursor.fetchone()[0]
        result["temporal_links"] = temporal_count
    return result


def propose_semantic_links(connection, authority, config, generation_id, seed_ids):
    """Read at most one seed batch; the caller supplies a read-only timed transaction."""
    if len(seed_ids) > SEMANTIC_SEED_BATCH_SIZE:
        raise ValueError("semantic seed batch exceeds its bound")
    with connection.cursor() as cursor:
        bind_user(cursor, authority)
        configure_ann(cursor, config, semantic=True)
        cursor.execute(
            _semantic_proposals(config),
            {
                "tenant": authority.tenant_id,
                "user": authority.user_id,
                "generation": generation_id,
                "ids": sorted(set(seed_ids)),
                "similarity": config.index.semantic_link_min_similarity,
                "semantic_neighbors": config.index.semantic_link_max_neighbors,
            },
            prepare=True,
        )
        return cursor.fetchall()


def publish_semantic_links(connection, authority, config, generation_id, seed_ids, proposals):
    """Recheck endpoints and capacity inside the caller's guarded user-row transaction."""
    if connection.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("semantic publication requires the caller's transaction")
    connection.execute("SET LOCAL jit = off")
    seeds = set(seed_ids)
    pairs = {}
    for seed, target, weight in proposals:
        if seed not in seeds or seed == target or not 0 < weight <= 1:
            raise ValueError("invalid semantic proposal")
        if weight < config.index.semantic_link_min_similarity:
            raise ValueError("semantic proposal is below the similarity threshold")
        pairs[seed, target] = max(weight, pairs.get((seed, target), 0))
    endpoints = seeds | {target for _, target in pairs}
    parameters = {
        "tenant": authority.tenant_id,
        "user": authority.user_id,
        "generation": generation_id,
        "ids": sorted(endpoints),
    }
    eligible = connection.execute(_seeds() + "SELECT unit_id FROM seeds", parameters).fetchall()
    missing = endpoints - {row[0] for row in eligible}
    if missing:
        # A committed seed can be physically removed before its queued batch
        # runs. Discard it along with withdrawn attributions, retaining other
        # seeds. Existing unrelated endpoints must still pass the full check.
        withdrawn = connection.execute(
            "SELECT id FROM unnest(%s::text[]) id LEFT JOIN search_units u "
            "ON u.tenant_id=%s AND u.user_id=%s AND u.unit_id=id "
            "WHERE (u.unit_id IS NULL AND id=ANY(%s)) OR (u.generation_id=%s AND u.kind='fact' "
            "AND (u.locator->>'support_only'='true' OR EXISTS (SELECT 1 FROM support sp "
            "WHERE (sp.tenant_id,sp.user_id,sp.memory_id)=(u.tenant_id,u.user_id,u.memory_id) "
            "AND sp.support_kind='attribution')))",
            (sorted(missing), authority.tenant_id, authority.user_id, sorted(seeds), generation_id),
        ).fetchall()
        if missing != {row[0] for row in withdrawn}:
            raise StaleIndexWork("semantic proposal endpoints are no longer eligible")
        seeds -= missing
        pairs = {pair: weight for pair, weight in pairs.items() if missing.isdisjoint(pair)}
    existing = {seed: set() for seed in seeds}
    for seed, target in connection.execute(
        "SELECT source_id,target_id FROM unit_links WHERE tenant_id=%s AND user_id=%s "
        "AND source_id=ANY(%s) AND kind='semantic'",
        (authority.tenant_id, authority.user_id, sorted(seeds)),
    ).fetchall():
        existing[seed].add(target)
    retained = []
    by_seed = {seed: [] for seed in seeds}
    for (seed, target), weight in pairs.items():
        if target not in existing[seed]:
            by_seed[seed].append((target, weight))
    for seed in sorted(seeds):
        remaining = max(0, config.index.semantic_link_max_neighbors - len(existing[seed]))
        ordered = sorted(
            by_seed[seed],
            key=lambda item: (-item[1], item[0]),
        )
        retained.extend((seed, target, weight) for target, weight in ordered[:remaining])
    if not retained:
        return 0
    return connection.execute(
        "INSERT INTO unit_links(tenant_id,user_id,source_id,target_id,kind,weight) "
        "SELECT %s,%s,p.source_id,p.target_id,'semantic',p.weight "
        "FROM unnest(%s::text[],%s::text[],%s::double precision[]) "
        "AS p(source_id,target_id,weight) ON CONFLICT DO NOTHING",
        (
            authority.tenant_id,
            authority.user_id,
            [row[0] for row in retained],
            [row[1] for row in retained],
            [row[2] for row in retained],
        ),
    ).rowcount


def build_links(connection, authority, config, generation_id, new_fact_ids):
    """Construct both link kinds inside an already guarded transaction."""
    result = build_temporal_links(connection, authority, config, generation_id, new_fact_ids)
    ids = sorted(
        row[0]
        for row in connection.execute(
            _seeds() + "SELECT unit_id FROM seeds",
            {
                "tenant": authority.tenant_id,
                "user": authority.user_id,
                "generation": generation_id,
                "ids": sorted(set(new_fact_ids)),
            },
        ).fetchall()
    )
    for offset in range(0, len(ids), SEMANTIC_SEED_BATCH_SIZE):
        batch = ids[offset : offset + SEMANTIC_SEED_BATCH_SIZE]
        proposals = propose_semantic_links(connection, authority, config, generation_id, batch)
        result["semantic_links"] += publish_semantic_links(
            connection, authority, config, generation_id, batch, proposals
        )
    return result
