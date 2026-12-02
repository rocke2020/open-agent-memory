-- The migrator applies all pending versions in one transaction. On a direct
-- upgrade from the user-policy schema, carry its configured policies forward.
-- A server already on 0044 or later retired this column; its current settings win.
UPDATE users AS u
SET profile_refresh_overrides = jsonb_strip_nulls(p.policy)
    || CASE WHEN p.policy->'refresh_cron' = 'null'::jsonb
            THEN '{"refresh_cron":""}'::jsonb ELSE '{}'::jsonb END
    || CASE WHEN p.policy->'full_refresh_cron' = 'null'::jsonb
            THEN '{"full_refresh_cron":""}'::jsonb ELSE '{}'::jsonb END
FROM profile_refresh_policies AS p
WHERE (u.tenant_id,u.user_id) = (p.tenant_id,p.user_id)
  AND p.profile_id = 'user' AND p.policy <> '{}'::jsonb
  AND EXISTS (
      SELECT 1 FROM schema_migrations
      WHERE version = 44 AND xmin = pg_current_xact_id()::xid
        AND applied_at >= transaction_timestamp()
  );
