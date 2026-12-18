"""Current labels from validated name changes on eligible fact support."""

# name_support includes all eligible witnesses for each scoped entity, even
# when only the historical mention is on the requested page. A replacement
# carries its own support and survives withdrawal of the original fact.
ENTITY_NAME_CHANGES = """
, name_changes AS (
    SELECT n.tenant_id,n.user_id,n.generation_id,n.entity_id,
           n.name_id AS new_name_id,n.name_text AS new_name,
           n.locator->'name_change'->>'old_name_id' AS old_name_id,
           n.locator->'name_change'->>'kind' AS kind,
           row_number() OVER (
               PARTITION BY n.tenant_id,n.user_id,n.generation_id,n.entity_id
               ORDER BY e.accepted_seq DESC,
                        (n.locator->>'message_index')::int DESC NULLS LAST,
                        (n.locator->>'passage_index')::int DESC NULLS LAST,
                        u.ordinal DESC,u.unit_id DESC
           ) AS position
    FROM name_support n
    JOIN search_units u USING(tenant_id,user_id,generation_id,memory_id)
    JOIN evidence e USING(tenant_id,user_id,evidence_id)
    WHERE u.kind='fact' AND n.support_kind='canonical'
      AND n.locator->'name_change'->>'entity_id'=n.entity_id
      AND n.locator->'name_change'->>'new_name_id'=n.name_id
      AND n.locator->'name_change'->>'kind' IN ('correction','rename')
), current_name_changes AS (
    SELECT * FROM name_changes WHERE position=1
), former_names AS (
    SELECT DISTINCT ON (tenant_id,user_id,generation_id,entity_id,old_name_id)
           tenant_id,user_id,generation_id,entity_id,old_name_id AS name_id,kind
    FROM name_changes
    ORDER BY tenant_id,user_id,generation_id,entity_id,old_name_id,position
)
"""
