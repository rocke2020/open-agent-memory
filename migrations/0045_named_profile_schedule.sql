-- User settings inherit the server policy; named Profiles inherit their user.
ALTER TABLE users ADD COLUMN profile_refresh_overrides jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE profile_refresh_policies
    ADD COLUMN profile_id text NOT NULL DEFAULT 'user',
    ADD COLUMN overrides jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN instruction text;
ALTER TABLE profile_refresh_policies DROP CONSTRAINT profile_refresh_policies_pkey;
ALTER TABLE profile_refresh_policies
    ADD PRIMARY KEY (tenant_id, user_id, profile_id);

-- Active old-wire refreshes already own the next instruction. Preserve explicit
-- JSON null resets rather than falling back to an older saved instruction.
UPDATE profile_refresh_policies AS p
SET instruction = (
    SELECT candidate.instruction
    FROM (
        (
            SELECT operation.stage_state->>'instruction' AS instruction, 0 AS priority
            FROM operations AS operation
            WHERE (operation.tenant_id, operation.user_id) = (p.tenant_id, p.user_id)
              AND operation.kind = 'refresh_profile'
              AND operation.status IN ('accepted', 'running')
              AND operation.cancellation_revision = 0
              AND COALESCE(operation.stage_state->>'profile_id', 'user') = p.profile_id
              AND operation.stage_state ? 'instruction'
            ORDER BY operation.created_at DESC, operation.operation_id DESC
            LIMIT 1
        )
        UNION ALL
        (
            SELECT snapshot.instruction, 1 AS priority
            FROM profiles AS snapshot
            WHERE (snapshot.tenant_id, snapshot.user_id, snapshot.profile_id)
                = (p.tenant_id, p.user_id, p.profile_id)
            ORDER BY snapshot.profile_revision DESC
            LIMIT 1
        )
    ) AS candidate
    ORDER BY candidate.priority
    LIMIT 1
);

-- Existing enrollment trigger supplies the default profile_id and empty overrides.
GRANT SELECT (profile_id, overrides) ON profile_refresh_policies TO oam_profile_schedule_owner;
GRANT SELECT (profile_refresh_overrides) ON users TO oam_profile_schedule_owner;
DROP INDEX profile_refresh_policies_due;
CREATE INDEX profile_refresh_policies_due
    ON profile_refresh_policies (next_check_at, tenant_id, user_id, profile_id)
    WHERE NOT paused;

-- The queue cannot read user content; its definer returns only bounded identities.
-- When server scheduling is disabled, inspect only explicit child trigger opt-ins.
CREATE FUNCTION oam_due_profile_instances(
    p_limit integer, p_poll_seconds integer, p_server_enabled boolean
)
RETURNS TABLE (tenant_id text, user_id text, profile_id text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
        RAISE EXCEPTION 'profile discovery limit must be between 1 and 1000'
            USING ERRCODE = '22023';
    END IF;
    IF p_poll_seconds IS NULL OR p_poll_seconds < 1 OR p_poll_seconds > 3600 THEN
        RAISE EXCEPTION 'profile poll seconds must be between 1 and 3600'
            USING ERRCODE = '22023';
    END IF;
    IF p_server_enabled IS NULL THEN
        RAISE EXCEPTION 'server scheduling state must not be null' USING ERRCODE = '22023';
    END IF;

    RETURN QUERY
    WITH due AS (
        SELECT p.tenant_id, p.user_id, p.profile_id
        FROM public.profile_refresh_policies AS p
        JOIN public.users AS u USING (tenant_id, user_id)
        WHERE NOT p.paused AND u.state = 'active'
          AND p.next_check_at <= clock_timestamp()
          AND (
              p_server_enabled
              OR COALESCE(p.overrides->>'refresh_after_consolidation',
                          u.profile_refresh_overrides->>'refresh_after_consolidation') = 'true'
              OR NULLIF(COALESCE(p.overrides->>'refresh_cron',
                                u.profile_refresh_overrides->>'refresh_cron'), '') IS NOT NULL
              OR NULLIF(COALESCE(p.overrides->>'full_refresh_cron',
                                u.profile_refresh_overrides->>'full_refresh_cron'), '') IS NOT NULL
          )
        ORDER BY p.next_check_at, p.tenant_id, p.user_id, p.profile_id
        LIMIT p_limit
        FOR UPDATE OF p SKIP LOCKED
    )
    UPDATE public.profile_refresh_policies AS p
    SET next_check_at = clock_timestamp() + make_interval(secs => p_poll_seconds)
    FROM due AS d
    WHERE (p.tenant_id, p.user_id, p.profile_id) = (d.tenant_id, d.user_id, d.profile_id)
    RETURNING p.tenant_id, p.user_id, p.profile_id;
END
$function$;
ALTER FUNCTION oam_due_profile_instances(integer, integer, boolean)
    OWNER TO oam_profile_schedule_owner;
REVOKE ALL ON FUNCTION oam_due_profile_instances(integer, integer, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_due_profile_instances(integer, integer, boolean) TO oam_queue;
DROP FUNCTION oam_due_profile_users(integer, integer);
