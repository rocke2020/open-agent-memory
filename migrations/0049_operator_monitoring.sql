-- A bounded, identifier-free view for the authenticated deployment administrator.
CREATE INDEX work_units_monitoring_live_idx
    ON work_units(available_at,tenant_id,user_id,work_unit_id)
    WHERE status IN ('queued','retry_wait','running');
CREATE INDEX operations_monitoring_recent_idx
    ON operations(created_at DESC,tenant_id,user_id,operation_id);

CREATE FUNCTION oam_operator_monitoring() RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    WITH live AS MATERIALIZED (
        SELECT status,available_at,lease_expires_at,tenant_id,user_id,work_unit_id
        FROM public.work_units
        WHERE status IN ('queued','retry_wait','running')
        ORDER BY available_at,tenant_id,user_id,work_unit_id
        LIMIT 10001
    ), sampled AS (
        SELECT * FROM live ORDER BY available_at,tenant_id,user_id,work_unit_id LIMIT 10000
    ), recent AS (
        SELECT kind,status,created_at,updated_at,stage_state,tenant_id,user_id,operation_id
        FROM public.operations
        ORDER BY created_at DESC,tenant_id,user_id,operation_id
        LIMIT 20
    )
    SELECT jsonb_build_object(
        'observed_at', statement_timestamp(),
        'queue', (
            SELECT jsonb_build_object(
                'ready',count(*) FILTER (WHERE status IN ('queued','retry_wait')
                    AND available_at<=statement_timestamp()),
                'scheduled',count(*) FILTER (WHERE status IN ('queued','retry_wait')
                    AND available_at>statement_timestamp()),
                'running',count(*) FILTER (WHERE status='running'
                    AND lease_expires_at>statement_timestamp()),
                'expired_leases',count(*) FILTER (WHERE status='running'
                    AND lease_expires_at<=statement_timestamp()),
                'oldest_ready_seconds',EXTRACT(EPOCH FROM statement_timestamp()-
                    min(available_at) FILTER (WHERE status IN ('queued','retry_wait')
                    AND available_at<=statement_timestamp())),
                'sampled',count(*),
                'has_more',(SELECT count(*)>10000 FROM live),
                'limit',10000
            ) FROM sampled
        ),
        'recent_operations',COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'kind',r.kind,'status',r.status,
                'created_at',r.created_at,'updated_at',r.updated_at,
                'usage',COALESCE((SELECT jsonb_object_agg(token.key,token.value)
                    FROM jsonb_each(CASE WHEN jsonb_typeof(r.stage_state->'usage')='object'
                        THEN r.stage_state->'usage' ELSE '{}'::jsonb END) token
                    WHERE (token.key IN ('input_tokens','output_tokens','total_tokens',
                        'reasoning_tokens','cached_input_tokens','uncached_input_tokens',
                        'cache_creation_input_tokens')
                        AND jsonb_typeof(token.value) IN ('number','null'))
                        OR (token.key='coverage' AND token.value IN ('"complete"','"partial"'))
                ),'{}'::jsonb),
                'embedding_usage',COALESCE((SELECT jsonb_object_agg(token.key,token.value)
                    FROM jsonb_each(CASE WHEN jsonb_typeof(r.stage_state->'embedding_usage')='object'
                        THEN r.stage_state->'embedding_usage' ELSE '{}'::jsonb END) token
                    WHERE (token.key IN ('input_tokens','output_tokens','total_tokens',
                        'reasoning_tokens','cached_input_tokens','uncached_input_tokens',
                        'cache_creation_input_tokens')
                        AND jsonb_typeof(token.value) IN ('number','null'))
                        OR (token.key='coverage' AND token.value IN ('"complete"','"partial"'))
                ),'{}'::jsonb)
            ) ORDER BY r.created_at DESC,r.tenant_id,r.user_id,r.operation_id) FROM recent r
        ),'[]'::jsonb)
    )
$$;
ALTER FUNCTION oam_operator_monitoring() OWNER TO oam_queue_owner;
REVOKE ALL ON FUNCTION oam_operator_monitoring() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_operator_monitoring() TO oam_api;
