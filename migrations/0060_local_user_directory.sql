-- Permit the local directory only while this database remains rootless.
CREATE FUNCTION oam_is_unkeyed()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT EXISTS (
        SELECT 1 FROM public.bootstrap_state
        WHERE singleton = true AND phase = 'uninitialized' AND auto_dev_initialized
    )
    AND NOT EXISTS (SELECT 1 FROM public.credentials)
    AND EXISTS (
        SELECT 1 FROM public.tenants WHERE tenant_id = 'default' AND state = 'active'
    )
$function$;
ALTER FUNCTION oam_is_unkeyed() OWNER TO oam_auth_owner;
REVOKE ALL ON FUNCTION oam_is_unkeyed() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_is_unkeyed() TO oam_api, oam_user_list_owner;

-- Both directory entry points reuse the tenant-scoped query. The API role
-- cannot invoke it directly or choose a tenant for the local directory.
CREATE FUNCTION oam_list_tenant_users(
    p_tenant_id text,
    p_limit integer,
    p_offset bigint,
    p_last_write_at_gte timestamptz
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
DECLARE
    result jsonb;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 10000 THEN
        RAISE EXCEPTION 'user page limit must be between 1 and 10000'
            USING ERRCODE = '22023';
    END IF;
    IF p_offset IS NULL OR p_offset < 0 THEN
        RAISE EXCEPTION 'user page offset must be non-negative' USING ERRCODE = '22023';
    END IF;

    PERFORM pg_catalog.set_config('oam.admin_tenant_id', p_tenant_id, true);
    SELECT pg_catalog.jsonb_build_object(
        'items', COALESCE(
            (SELECT pg_catalog.jsonb_agg(
                pg_catalog.jsonb_build_object(
                    'user_id', page.user_id,
                    'last_write_at', page.last_write_at
                ) ORDER BY page.user_id COLLATE "C"
            ) FROM (
                SELECT u.user_id, u.last_write_at
                FROM public.users AS u
                WHERE u.tenant_id = p_tenant_id
                  AND u.state = 'active'
                  AND (p_last_write_at_gte IS NULL OR u.last_write_at >= p_last_write_at_gte)
                ORDER BY u.user_id COLLATE "C"
                LIMIT p_limit OFFSET p_offset
            ) AS page), '[]'::jsonb
        ),
        'total', (
            SELECT count(*)
            FROM public.users AS u
            WHERE u.tenant_id = p_tenant_id
              AND u.state = 'active'
              AND (p_last_write_at_gte IS NULL OR u.last_write_at >= p_last_write_at_gte)
        )
    ) INTO result;
    RETURN result;
END
$function$;

ALTER FUNCTION oam_list_tenant_users(text, integer, bigint, timestamptz) OWNER TO oam_user_list_owner;
REVOKE ALL ON FUNCTION oam_list_tenant_users(text, integer, bigint, timestamptz) FROM PUBLIC;

CREATE OR REPLACE FUNCTION oam_list_users(
    p_actor_secret_digest bytea,
    p_limit integer,
    p_offset bigint,
    p_last_write_at_gte timestamptz
)
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT public.oam_list_tenant_users(
        public.oam_credential_admin_tenant(p_actor_secret_digest),
        p_limit, p_offset, p_last_write_at_gte
    )
$function$;

CREATE FUNCTION oam_list_local_users(
    p_limit integer,
    p_offset bigint,
    p_last_write_at_gte timestamptz
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
BEGIN
    IF NOT public.oam_is_unkeyed() THEN
        RAISE EXCEPTION 'local user directory requires an unkeyed database'
            USING ERRCODE = '42501';
    END IF;
    RETURN public.oam_list_tenant_users('default', p_limit, p_offset, p_last_write_at_gte);
END
$function$;
ALTER FUNCTION oam_list_local_users(integer, bigint, timestamptz) OWNER TO oam_user_list_owner;
REVOKE ALL ON FUNCTION oam_list_local_users(integer, bigint, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_list_local_users(integer, bigint, timestamptz) TO oam_api;
