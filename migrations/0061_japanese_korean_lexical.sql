-- The migration runner streams affected bodies and names through the same
-- analyzer used by writers before recording this version in schema_migrations.
-- Fail if forced RLS would conceal any owner. Readers may continue.
SET LOCAL row_security = off;
LOCK TABLE search_units, entity_names IN SHARE ROW EXCLUSIVE MODE;
-- Older runners must fail rather than record a lock-only migration.
__OAM_REFRESH_SCRIPT_TERMS__
