-- Only new worker claims have an owner for their background model permits.
-- A legacy permit identifies an entire process and cannot safely be matched.
ALTER TABLE attempts ADD COLUMN permit_owner uuid;
CREATE UNIQUE INDEX attempts_permit_owner_idx ON attempts(permit_owner)
    WHERE permit_owner IS NOT NULL;
GRANT SELECT (permit_id, owner_id, state, expires_at, background),
      UPDATE (state, updated_at, reconciliation_reason, reconciled_by)
    ON model_permits TO oam_queue_owner;
GRANT SELECT (tenant_id, user_id, profile_id, paused), UPDATE (paused)
    ON profile_refresh_policies TO oam_queue_owner;
CREATE POLICY profile_recovery_read ON profile_refresh_policies
    FOR SELECT TO oam_queue_owner USING (true);
CREATE POLICY profile_recovery_pause ON profile_refresh_policies
    FOR UPDATE TO oam_queue_owner USING (true) WITH CHECK (paused);

CREATE FUNCTION oam_recover_interrupted_inference() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $function$
DECLARE
    lost record;
BEGIN
    -- Sweep independently: a permit can outlive its claim or a cancelled operation.
    WITH expired AS (
        SELECT p.permit_id
        FROM public.model_permits p
        JOIN public.attempts a ON a.permit_owner=p.owner_id
        JOIN public.work_units w USING (tenant_id,user_id,work_unit_id)
        WHERE p.background AND p.state IN ('dispatched','unknown')
          AND p.expires_at<=clock_timestamp()
          AND NOT (w.status='running' AND w.fence=a.fence AND w.owner_id=a.owner_id
                   AND w.lease_expires_at>clock_timestamp())
        ORDER BY p.expires_at,p.permit_id
        FOR UPDATE OF p,w SKIP LOCKED LIMIT 32
    )
    UPDATE public.model_permits p SET state='forced_release', updated_at=clock_timestamp(),
        reconciliation_reason='worker claim and model deadline expired', reconciled_by=current_user
    FROM expired e WHERE p.permit_id=e.permit_id;

    FOR lost IN
        SELECT w.tenant_id,w.user_id,w.work_unit_id,w.operation_id,w.stage,w.fence,
               w.attempts_remaining,a.attempt_id,o.stage_state,o.created_at
        FROM public.work_units w
        JOIN public.operations o USING (tenant_id,user_id,operation_id)
        JOIN public.attempts a USING (tenant_id,user_id,work_unit_id)
        WHERE w.status='running' AND w.lease_expires_at<=clock_timestamp()
          AND o.status IN ('accepted','running') AND o.cancellation_revision=0
          AND (a.owner_id,a.fence)=(w.owner_id,w.fence)
          AND a.permit_owner IS NOT NULL
          AND ((w.attempts_remaining>0 AND a.disposition='unknown_external_outcome'
                AND a.request_ref IS NOT NULL AND a.finished_at IS NULL
                AND w.stage IN ('index_source','consolidate','consolidate_batch','refresh_profile'))
            OR (w.attempts_remaining=0 AND w.stage IN ('refresh_profile','consolidate')))
        ORDER BY w.lease_expires_at,w.work_unit_id
        FOR UPDATE OF w,o,a SKIP LOCKED LIMIT 32
    LOOP
        IF lost.attempts_remaining>0 THEN
            -- Preserve paid-call reservations and checkpoints. Ordinary claim admission
            -- owns the next attempt, including holds, dependencies and the new fence.
            UPDATE public.attempts SET disposition='failed',finished_at=clock_timestamp(),
                usage=COALESCE(usage,'{}'::jsonb)||'{"coverage":"partial"}'::jsonb
            WHERE (tenant_id,user_id,work_unit_id,attempt_id)=
                  (lost.tenant_id,lost.user_id,lost.work_unit_id,lost.attempt_id);
            RAISE LOG 'Interrupted inference operation=% attempt=% fence=% remaining=%',
                lost.operation_id,lost.attempt_id,lost.fence,lost.attempts_remaining;
            CONTINUE;
        END IF;

        -- Source, batch and PDF work have their own final-lease settlement.
        -- Keep an exhausted unknown attempt available for explicit reconciliation.
        UPDATE public.work_units SET status='failed_terminal',updated_at=clock_timestamp()
        WHERE (tenant_id,user_id,work_unit_id)=(lost.tenant_id,lost.user_id,lost.work_unit_id);
        UPDATE public.attempts SET disposition='failed',finished_at=clock_timestamp()
        WHERE (tenant_id,user_id,work_unit_id,attempt_id)=
              (lost.tenant_id,lost.user_id,lost.work_unit_id,lost.attempt_id)
          AND disposition='claimed';
        UPDATE public.operations SET status='partial_failed',updated_at=clock_timestamp(),
            stage_state=stage_state||'{"error":"InferenceLeaseExhausted"}'::jsonb
        WHERE (tenant_id,user_id,operation_id)=(lost.tenant_id,lost.user_id,lost.operation_id);
        IF lost.stage='refresh_profile' THEN
            UPDATE public.profile_refresh_policies p SET paused=true
            WHERE (p.tenant_id,p.user_id,p.profile_id)=
                  (lost.tenant_id,lost.user_id,COALESCE(lost.stage_state->>'profile_id','user'))
              AND NOT EXISTS (
                  SELECT 1 FROM public.operations newer
                  WHERE (newer.tenant_id,newer.user_id)=(p.tenant_id,p.user_id)
                    AND newer.kind='refresh_profile' AND newer.created_at>lost.created_at
                    AND COALESCE(newer.stage_state->>'profile_id','user')=p.profile_id
              );
        ELSE
            UPDATE public.operations SET updated_at=clock_timestamp(),
                stage_state=stage_state||'{"consolidation_status":"failed"}'::jsonb
            WHERE (tenant_id,user_id,operation_id)=
                  (lost.tenant_id,lost.user_id,lost.stage_state->>'source_operation_id');
        END IF;
    END LOOP;
END
$function$;
ALTER FUNCTION oam_recover_interrupted_inference() OWNER TO oam_queue_owner;
REVOKE ALL ON FUNCTION oam_recover_interrupted_inference() FROM PUBLIC;

CREATE FUNCTION oam_claim_attempt(
    p_worker_id text, p_attempt_id text, p_lease_seconds integer, p_user_concurrency integer,
    p_claim_semantic_links boolean, p_claim_consolidation_batches boolean, p_settle_pdf boolean
) RETURNS TABLE (
    tenant_id text, user_id text, work_unit_id text, operation_id text, stage text,
    attempt_id text, fence bigint, lease_expires_at timestamptz, permit_owner uuid
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $function$
DECLARE
    claimed record;
    new_owner uuid;
BEGIN
    PERFORM public.oam_recover_interrupted_inference();
    PERFORM public.oam_settle_expired_semantic_work();
    IF p_settle_pdf THEN PERFORM public.oam_settle_expired_pdf_work(); END IF;
    SELECT * INTO claimed FROM public.oam_claim_work(
        p_worker_id,p_attempt_id,p_lease_seconds,p_user_concurrency,
        p_claim_semantic_links,p_claim_consolidation_batches);
    IF NOT FOUND THEN RETURN; END IF;
    new_owner := gen_random_uuid();
    UPDATE public.attempts a SET permit_owner=new_owner
    WHERE (a.tenant_id,a.user_id,a.work_unit_id,a.attempt_id)=
          (claimed.tenant_id,claimed.user_id,claimed.work_unit_id,claimed.attempt_id);
    RETURN QUERY SELECT claimed.tenant_id,claimed.user_id,claimed.work_unit_id,
        claimed.operation_id,claimed.stage,claimed.attempt_id,claimed.fence,
        claimed.lease_expires_at,new_owner;
END
$function$;
ALTER FUNCTION oam_claim_attempt(text,text,integer,integer,boolean,boolean,boolean)
    OWNER TO oam_queue_owner;
REVOKE ALL ON FUNCTION oam_claim_attempt(text,text,integer,integer,boolean,boolean,boolean)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_claim_attempt(text,text,integer,integer,boolean,boolean,boolean)
    TO oam_queue;
