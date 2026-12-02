-- User creation runs under several narrowly scoped roles. This trigger owns only
-- insertion of the matching scheduling row, including under forced RLS.
GRANT INSERT (tenant_id, user_id) ON profile_refresh_policies
    TO oam_profile_schedule_owner;
CREATE POLICY profile_refresh_policies_schedule_insert ON profile_refresh_policies
    FOR INSERT TO oam_profile_schedule_owner WITH CHECK (true);

CREATE FUNCTION oam_initialize_profile_schedule()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
BEGIN
    INSERT INTO public.profile_refresh_policies (tenant_id, user_id)
    VALUES (NEW.tenant_id, NEW.user_id);
    RETURN NEW;
END
$function$;
ALTER FUNCTION oam_initialize_profile_schedule() OWNER TO oam_profile_schedule_owner;
REVOKE ALL ON FUNCTION oam_initialize_profile_schedule() FROM PUBLIC;
CREATE TRIGGER users_initialize_profile_schedule
    AFTER INSERT ON users FOR EACH ROW
    EXECUTE FUNCTION oam_initialize_profile_schedule();

-- Configuration owns refresh behavior; retain existing rows as scheduling clocks.
INSERT INTO profile_refresh_policies (tenant_id, user_id)
SELECT tenant_id, user_id FROM users
ON CONFLICT (tenant_id, user_id) DO NOTHING;

-- Queued modes belonged to the removed per-user policy configuration.
UPDATE profile_refresh_policies SET pending_mode = NULL WHERE pending_mode IS NOT NULL;


-- Discover every active, unpaused user without interpreting legacy policy JSON.
CREATE FUNCTION oam_due_profile_users(p_limit integer, p_poll_seconds integer)
RETURNS TABLE (tenant_id text, user_id text)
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

    RETURN QUERY
    WITH due AS (
        SELECT p.tenant_id, p.user_id
        FROM public.profile_refresh_policies AS p
        JOIN public.users AS u USING (tenant_id, user_id)
        WHERE NOT p.paused
          AND p.next_check_at <= clock_timestamp()
          AND u.state = 'active'
        ORDER BY p.next_check_at, p.tenant_id, p.user_id
        LIMIT p_limit
        FOR UPDATE OF p SKIP LOCKED
    )
    UPDATE public.profile_refresh_policies AS p
    SET next_check_at = clock_timestamp() + make_interval(secs => p_poll_seconds)
    FROM due AS d
    WHERE (p.tenant_id, p.user_id) = (d.tenant_id, d.user_id)
    RETURNING p.tenant_id, p.user_id;
END
$function$;
ALTER FUNCTION oam_due_profile_users(integer, integer)
    OWNER TO oam_profile_schedule_owner;
REVOKE ALL ON FUNCTION oam_due_profile_users(integer, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_due_profile_users(integer, integer) TO oam_queue;

-- The superseded entry point must not continue interpreting old policy values.
DROP FUNCTION oam_due_profile_policies(integer, integer);
