-- Support user-scoped correction lookups without scanning ordinary facts.
CREATE INDEX search_units_name_changes
    ON search_units (tenant_id, user_id, generation_id)
    WHERE kind = 'fact' AND locator ? 'name_change';
