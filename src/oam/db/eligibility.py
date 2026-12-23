"""Authoritative current-source and support eligibility for retrieval projections."""

_ACTIVE_SUPPORT_PREDICATE = """
p.evidence_id=e.evidence_id AND p.visible_to IS NULL
AND e.status='active'
AND v.status='active' AND s.status='active' AND s.active_version=v.source_version
AND (
    (s.input_role='interaction' AND e.learning_eligible
     AND sp.support_kind NOT IN ('resource','attribution')
     AND (CASE WHEN sp.span->>'support_only'='true' OR sp.support_kind='subject' THEN
         p.locator->>'support_only'='true'
         AND p.normalized_text=sp.span->>'quote'
         AND sp.span @> p.locator
         AND p.locator->>'role'=CASE WHEN sp.support_kind IN ('subject','request')
                                       THEN 'user' ELSE 'assistant' END
         ELSE p.locator->>'support_only' IS NULL END))
    OR (s.input_role='evidence_resource' AND sp.support_kind='resource'
        AND COALESCE(p.locator->>'content_kind','')<>'image'
        AND sp.span->>'source_id'=e.source_id
        AND sp.span->>'source_version'=CAST(e.source_version AS text)
        AND sp.span->>'passage_id'=p.passage_id AND sp.span @> p.locator
        AND sp.span->>'parse_revision'=CAST(p.parse_revision AS text)
        AND length(sp.span->>'quote')>0 AND strpos(p.normalized_text,sp.span->>'quote')>0)
)
""".strip()

# Keep ordinary citations unchanged. A Resource quote must also be usable by
# a host carrying this dependency into its next retained assistant message.
SUPPORT_CITATION_FIELDS = """
CASE WHEN sp.support_kind='resource' THEN
    sp.span || jsonb_build_object('support_kind',sp.support_kind)
WHEN sp.span->>'support_only'='true' OR sp.support_kind='statement'
    THEN jsonb_build_object('support_kind',sp.support_kind)
ELSE '{}'::jsonb END
""".strip()

ELIGIBLE_SUPPORT = f"""
SELECT sp.*, p.generation_id, e.source_id, e.source_version, e.event_time
FROM support sp
JOIN passages p USING (tenant_id, user_id, passage_id)
JOIN evidence e ON (e.tenant_id,e.user_id,e.evidence_id) =
                   (sp.tenant_id,sp.user_id,sp.evidence_id)
JOIN source_versions v ON (v.tenant_id,v.user_id,v.source_id,v.source_version) =
                         (e.tenant_id,e.user_id,e.source_id,e.source_version)
JOIN sources s ON (s.tenant_id,s.user_id,s.source_id) =
                 (e.tenant_id,e.user_id,e.source_id)
WHERE sp.tenant_id=current_setting('oam.tenant_id',true)
  AND sp.user_id=current_setting('oam.user_id',true)
  AND {_ACTIVE_SUPPORT_PREDICATE}
""".strip()

# One parent per scalar lookup prevents stale statistics from turning support
# validation into repeatedly reordered whole-user joins. Missing parents fail closed.
_ALL_CURRENT_MEMORY_SUPPORT = f"""
EXISTS (
    SELECT 1 FROM support sp
    WHERE (sp.tenant_id,sp.user_id,sp.memory_id) =
          (m.tenant_id,m.user_id,m.memory_id)
    HAVING count(*)>0 AND (
        bool_and(sp.support_kind NOT IN ('resource','subject') AND sp.span->>'support_only' IS NULL)
        OR (bool_and(sp.span->>'independent_action'='true')
            AND bool_or(sp.support_kind='request') AND bool_or(sp.support_kind='source'))
        OR (bool_or(sp.support_kind='source' AND sp.span->>'support_only'='true')
            AND bool_or(sp.support_kind='subject') AND bool_or(sp.support_kind='resource'))
    ) AND bool_and(COALESCE((
        SELECT (
            SELECT (
                SELECT (
                    SELECT p.generation_id=m.generation_id AND {_ACTIVE_SUPPORT_PREDICATE}
                    FROM sources s
                    WHERE (s.tenant_id,s.user_id,s.source_id) =
                          (sp.tenant_id,sp.user_id,e.source_id)
                )
                FROM source_versions v
                WHERE (v.tenant_id,v.user_id,v.source_id,v.source_version) =
                      (sp.tenant_id,sp.user_id,e.source_id,e.source_version)
            )
            FROM evidence e
            WHERE (e.tenant_id,e.user_id,e.evidence_id) =
                  (sp.tenant_id,sp.user_id,sp.evidence_id)
        )
        FROM passages p
        WHERE (p.tenant_id,p.user_id,p.passage_id) =
              (sp.tenant_id,sp.user_id,sp.passage_id)
        OFFSET 0
    ),false))
    OFFSET 0
)
""".strip()

_ELIGIBLE_MEMORIES = f"""
    SELECT m.* FROM memories m
    WHERE m.tenant_id=current_setting('oam.tenant_id',true)
      AND m.user_id=current_setting('oam.user_id',true)
      AND m.lifecycle_state='active' AND m.visible_to IS NULL
      AND {_ALL_CURRENT_MEMORY_SUPPORT}
""".strip()

# A linked conversation span is inspectable only while a live finding cites it.
INSPECTABLE_PASSAGE = f"""
(p.locator->>'support_only' IS NULL OR EXISTS (
    SELECT 1 FROM support sp JOIN ({_ELIGIBLE_MEMORIES}) m
    USING(tenant_id,user_id,memory_id)
    WHERE (sp.tenant_id,sp.user_id,sp.passage_id)=(p.tenant_id,p.user_id,p.passage_id)
))
""".strip()

_FACT_UNIT_ELIGIBILITY = f"""
OR (u.kind='fact' AND EXISTS (
    SELECT 1 FROM ({_ELIGIBLE_MEMORIES}) m
    WHERE (m.tenant_id,m.user_id,m.memory_id,m.generation_id) =
          (u.tenant_id,u.user_id,u.memory_id,u.generation_id)
))
""".strip()

_INSIGHT_UNIT_ELIGIBILITY = f"""
OR (u.kind='insight' AND EXISTS (
    SELECT 1 FROM insights i
    WHERE (i.tenant_id,i.user_id,i.insight_id,i.revision,i.generation_id) =
          (u.tenant_id,u.user_id,u.insight_id,u.insight_revision,u.generation_id)
      AND i.visible_to IS NULL
      AND (SELECT count(*) FROM insight_support sp
           WHERE (sp.tenant_id,sp.user_id,sp.insight_id,sp.insight_revision) =
                 (i.tenant_id,i.user_id,i.insight_id,i.revision)) >= 2
      AND NOT EXISTS (
          SELECT 1 FROM insight_support sp
          WHERE (sp.tenant_id,sp.user_id,sp.insight_id,sp.insight_revision) =
                (i.tenant_id,i.user_id,i.insight_id,i.revision)
            AND (sp.support_revision<>1 OR NOT EXISTS (
                SELECT 1 FROM ({_ELIGIBLE_MEMORIES}) m
                WHERE (m.tenant_id,m.user_id,m.memory_id,m.generation_id) =
                      (sp.tenant_id,sp.user_id,sp.memory_id,i.generation_id)
            ))
      )
))
""".strip()

ELIGIBLE_UNITS = f"""
SELECT u.* FROM search_units u
JOIN users owner ON (owner.tenant_id,owner.user_id)=(u.tenant_id,u.user_id)
WHERE u.tenant_id=current_setting('oam.tenant_id',true)
  AND u.user_id=current_setting('oam.user_id',true)
  AND owner.state='active'
  AND (
    (u.kind IN ('passage','resource_passage') AND EXISTS (
        SELECT 1 FROM passages p
        JOIN evidence e USING (tenant_id,user_id,evidence_id)
        JOIN source_versions v USING (tenant_id,user_id,source_id,source_version)
        JOIN sources s USING (tenant_id,user_id,source_id)
        WHERE (p.tenant_id,p.user_id,p.passage_id)=(u.tenant_id,u.user_id,u.passage_id)
          AND p.visible_to IS NULL AND p.generation_id=u.generation_id
          AND p.locator->>'support_only' IS NULL
          AND p.locator->>'has_attribution' IS NULL
          AND e.status='active' AND v.status='active' AND s.status='active'
          AND s.active_version=e.source_version
          AND ((u.origin='memory' AND s.input_role='interaction' AND e.learning_eligible)
               OR (u.origin='evidence' AND s.input_role='evidence_resource'))
    ))
    {_FACT_UNIT_ELIGIBILITY}
    {_INSIGHT_UNIT_ELIGIBILITY}
)
""".strip()

# Candidate-ordered reads must check source support per candidate before their LIMIT.
# The OFFSET 0 barriers keep PostgreSQL from precomputing every user's support set.
_CANDIDATE_FACT_UNIT_ELIGIBILITY = f"""
OR (u.kind='fact' AND EXISTS (
    SELECT 1 FROM memories m
    WHERE (m.tenant_id,m.user_id,m.memory_id,m.generation_id) =
          (u.tenant_id,u.user_id,u.memory_id,u.generation_id)
      AND m.lifecycle_state='active' AND m.visible_to IS NULL
      AND {_ALL_CURRENT_MEMORY_SUPPORT}
))
""".strip()

ELIGIBLE_UNITS_CANDIDATE = ELIGIBLE_UNITS.replace(
    _FACT_UNIT_ELIGIBILITY, _CANDIDATE_FACT_UNIT_ELIGIBILITY
)
ELIGIBLE_UNITS_CANDIDATE_NO_INSIGHTS = ELIGIBLE_UNITS_CANDIDATE.replace(
    _INSIGHT_UNIT_ELIGIBILITY, "OR false"
)

ELIGIBLE_PASSAGE_UNITS = ELIGIBLE_UNITS.replace(_FACT_UNIT_ELIGIBILITY, "").replace(
    _INSIGHT_UNIT_ELIGIBILITY, ""
)


def repeats_resource_evidence(connection, key, memory_ids) -> bool:
    """The same passage cannot corroborate a repeated claim or quote."""
    return (
        connection.execute(
            "SELECT 1 FROM support sp JOIN memories m USING(tenant_id,user_id,memory_id) "
            "WHERE tenant_id=%s AND user_id=%s AND memory_id=ANY(%s) AND support_kind='resource' "
            "GROUP BY passage_id HAVING count(*)>count(DISTINCT span->>'quote') "
            "OR count(*)>count(DISTINCT canonical_claim) LIMIT 1",
            (*key, sorted(memory_ids)),
        ).fetchone()
        is not None
    )
