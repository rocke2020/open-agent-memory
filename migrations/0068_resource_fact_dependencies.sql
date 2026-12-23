-- An interaction can finish with a withheld finding when its document failed or
-- was withdrawn. Preserve the v38 claim protocol, including its worker limits.
CREATE INDEX resource_subject_lookup ON passages
    (tenant_id,user_id,(locator->>'subject_resource'),generation_id)
    WHERE locator ? 'subject_resource' AND visible_to IS NULL;

CREATE OR REPLACE FUNCTION oam_claim_work(
    p_worker_id text, p_attempt_id text, p_lease_seconds integer, p_user_concurrency integer,
    p_claim_semantic_links boolean, p_claim_consolidation_batches boolean
)
RETURNS TABLE (
    tenant_id text,
    user_id text,
    work_unit_id text,
    operation_id text,
    stage text,
    attempt_id text,
    fence bigint,
    lease_expires_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
DECLARE
    candidate_user record;
    active_claims bigint;
    active_l2 bigint;
BEGIN
    IF p_user_concurrency <= 0 OR p_lease_seconds <= 0 THEN
        RAISE EXCEPTION 'claim limits must be positive';
    END IF;
    IF p_claim_consolidation_batches THEN
        PERFORM public.oam_settle_expired_l2_batch_work();
    END IF;
    FOR candidate_user IN
        SELECT w.tenant_id, w.user_id
        FROM public.work_units AS w
        JOIN public.operations AS operation
          ON (operation.tenant_id, operation.user_id, operation.operation_id) =
             (w.tenant_id, w.user_id, w.operation_id)
        WHERE (
                w.status IN ('queued', 'retry_wait')
                OR (w.status = 'running' AND w.lease_expires_at <= clock_timestamp())
              )
          AND (p_claim_semantic_links OR w.stage <> 'index_semantic_links')
          AND (p_claim_consolidation_batches OR w.stage <> 'consolidate_batch')
          AND (w.stage NOT IN ('consolidate','consolidate_batch') OR NOT EXISTS (
              SELECT 1 FROM public.l2_claim_holds AS h
              WHERE (h.tenant_id,h.user_id)=(w.tenant_id,w.user_id) AND h.held
          ))
          AND w.available_at <= clock_timestamp()
          AND w.attempts_remaining > 0
          AND operation.status IN ('accepted', 'running')
          AND operation.cancellation_revision = 0
        GROUP BY w.tenant_id, w.user_id
        ORDER BY min(CASE WHEN w.stage IN ('consolidate','consolidate_batch')
                          THEN COALESCE(w.l2_priority_at,w.created_at)
                          ELSE w.available_at END),
                 min(w.created_at), w.tenant_id, w.user_id
    LOOP
        -- Serialize claim admission only; never acquire content row privileges.
        IF NOT pg_try_advisory_xact_lock(hashtextextended(
            'oam:user-claims:' || jsonb_build_array(
                candidate_user.tenant_id, candidate_user.user_id
            )::text, 0
        )) THEN
            CONTINUE;
        END IF;
        -- This statement runs after the user lock with a fresh committed view.
        SELECT count(*) INTO active_claims
        FROM public.work_units AS active
        WHERE active.tenant_id = candidate_user.tenant_id
          AND active.user_id = candidate_user.user_id
          AND active.status = 'running'
          AND active.lease_expires_at > clock_timestamp();
        IF active_claims >= p_user_concurrency THEN
            CONTINUE;
        END IF;
        SELECT count(*) INTO active_l2
        FROM public.work_units AS active
        WHERE active.tenant_id = candidate_user.tenant_id
          AND active.user_id = candidate_user.user_id
          AND active.stage IN ('consolidate','consolidate_batch')
          AND active.status = 'running'
          AND active.lease_expires_at > clock_timestamp();
        RETURN QUERY
        WITH candidate AS (
            SELECT w.tenant_id, w.user_id, w.work_unit_id, w.fence
            FROM public.work_units AS w
            JOIN public.operations AS operation
              ON (operation.tenant_id, operation.user_id, operation.operation_id) =
                 (w.tenant_id, w.user_id, w.operation_id)
            WHERE w.tenant_id = candidate_user.tenant_id
              AND w.user_id = candidate_user.user_id
              AND (
                    w.status IN ('queued', 'retry_wait')
                    OR (w.status = 'running' AND w.lease_expires_at <= clock_timestamp())
                  )
              AND (p_claim_semantic_links OR w.stage <> 'index_semantic_links')
          AND (p_claim_consolidation_batches OR w.stage <> 'consolidate_batch')
              AND (w.stage NOT IN ('consolidate','consolidate_batch') OR NOT EXISTS (
                  SELECT 1 FROM public.l2_claim_holds AS h
                  WHERE (h.tenant_id,h.user_id)=(w.tenant_id,w.user_id) AND h.held
              ))
              AND w.available_at <= clock_timestamp()
              AND w.attempts_remaining > 0
              AND operation.status IN ('accepted', 'running')
              AND operation.cancellation_revision = 0
              AND (operation.plan_sealed OR w.stage = 'plan')
              AND (w.stage NOT IN ('consolidate','consolidate_batch') OR active_l2 = 0)
              AND NOT EXISTS (
                  SELECT 1 FROM public.attempts AS unresolved
                  WHERE unresolved.tenant_id = w.tenant_id
                    AND unresolved.user_id = w.user_id
                    AND unresolved.work_unit_id = w.work_unit_id
                    AND unresolved.disposition = 'unknown_external_outcome'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM unnest(w.dependency_ids) AS dependency(work_unit_id)
                  LEFT JOIN public.work_units AS prior
                    ON prior.tenant_id = w.tenant_id
                   AND prior.user_id = w.user_id
                   AND prior.work_unit_id = dependency.work_unit_id
                  WHERE prior.status IS DISTINCT FROM 'succeeded'
                    AND (w.stage NOT IN ('refresh_profile','index_source') OR prior.status IS NULL
                         OR prior.status NOT IN ('failed_terminal','cancelled'))
              )
            ORDER BY CASE WHEN w.stage IN ('consolidate','consolidate_batch')
                              THEN COALESCE(w.l2_priority_at,w.created_at)
                              ELSE w.available_at END,
                     w.created_at, w.work_unit_id
            FOR UPDATE OF w SKIP LOCKED
            LIMIT 1
        ), claimed AS (
            UPDATE public.work_units AS work
            SET status = 'running', owner_id = p_worker_id,
                fence = candidate.fence + 1,
                lease_expires_at = clock_timestamp() + (p_lease_seconds * interval '1 second'),
                attempts_remaining = work.attempts_remaining - 1,
                updated_at = clock_timestamp()
            FROM candidate
            WHERE (work.tenant_id, work.user_id, work.work_unit_id) =
                  (candidate.tenant_id, candidate.user_id, candidate.work_unit_id)
            RETURNING work.tenant_id, work.user_id, work.work_unit_id,
                      work.operation_id, work.stage, work.fence, work.lease_expires_at
        ), numbered AS (
            SELECT claimed.*,
                   COALESCE((
                       SELECT max(existing.ordinal) FROM public.attempts AS existing
                       WHERE existing.tenant_id = claimed.tenant_id
                         AND existing.user_id = claimed.user_id
                         AND existing.work_unit_id = claimed.work_unit_id
                   ), 0) + 1 AS ordinal
            FROM claimed
        ), inserted AS (
            INSERT INTO public.attempts
                (tenant_id, user_id, work_unit_id, attempt_id, ordinal, owner_id, fence, disposition)
            SELECT numbered.tenant_id, numbered.user_id, numbered.work_unit_id,
                   p_attempt_id, numbered.ordinal, p_worker_id, numbered.fence, 'claimed'
            FROM numbered
            RETURNING attempts.tenant_id, attempts.user_id, attempts.work_unit_id, attempts.attempt_id
        )
        SELECT numbered.tenant_id, numbered.user_id, numbered.work_unit_id,
               numbered.operation_id, numbered.stage, inserted.attempt_id,
               numbered.fence, numbered.lease_expires_at
        FROM numbered
        JOIN inserted ON (inserted.tenant_id, inserted.user_id, inserted.work_unit_id) =
                         (numbered.tenant_id, numbered.user_id, numbered.work_unit_id);
        IF FOUND THEN
            RETURN;
        END IF;
    END LOOP;
END
$function$;

ALTER FUNCTION oam_claim_work(text, text, integer, integer, boolean, boolean) OWNER TO oam_queue_owner;
REVOKE ALL ON FUNCTION oam_claim_work(text, text, integer, integer, boolean, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_claim_work(text, text, integer, integer, boolean, boolean) TO oam_queue;
