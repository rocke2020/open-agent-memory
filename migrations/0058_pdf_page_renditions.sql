CREATE TABLE pdf_page_renditions (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    source_id text NOT NULL,
    source_version integer NOT NULL,
    page_number integer NOT NULL CHECK (page_number > 0),
    method text NOT NULL CHECK (method IN ('vlm', 'mineru')),
    operation_id text NOT NULL,
    markdown text,
    provenance jsonb NOT NULL DEFAULT '{}',
    completed_at timestamptz,
    CHECK ((markdown IS NULL) = (completed_at IS NULL)),
    PRIMARY KEY (tenant_id,user_id,source_id,source_version,page_number,method),
    UNIQUE (tenant_id,user_id,operation_id),
    FOREIGN KEY (tenant_id,user_id,source_id,source_version)
        REFERENCES source_versions(tenant_id,user_id,source_id,source_version) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id,user_id,operation_id)
        REFERENCES operations(tenant_id,user_id,operation_id) ON DELETE CASCADE
);
ALTER TABLE pdf_page_renditions ENABLE ROW LEVEL SECURITY;
ALTER TABLE pdf_page_renditions FORCE ROW LEVEL SECURITY;
CREATE POLICY pdf_page_renditions_user_policy ON pdf_page_renditions
    FOR ALL TO oam_content USING (oam_user_visible(tenant_id,user_id))
    WITH CHECK (oam_user_visible(tenant_id,user_id));
GRANT SELECT,INSERT,UPDATE,DELETE ON pdf_page_renditions TO oam_content;

-- The worker may recheck the initiating principal in its bound user scope.
-- Keep the general authorization and credential tables restricted to auth roles.
CREATE FUNCTION oam_pdf_reader_is_active(p_tenant text,p_user text,p_principal text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $function$
    SELECT p_tenant=NULLIF(current_setting('oam.tenant_id',true),'')
       AND p_user=NULLIF(current_setting('oam.user_id',true),'')
       AND EXISTS (SELECT 1 FROM public.tenants WHERE tenant_id=p_tenant AND state='active')
       AND public.oam_authorize_user(p_tenant,p_principal,p_user,'memory:read')
$function$;
ALTER FUNCTION oam_pdf_reader_is_active(text,text,text) OWNER TO oam_auth_owner;
REVOKE ALL ON FUNCTION oam_pdf_reader_is_active(text,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_pdf_reader_is_active(text,text,text) TO oam_content;

-- An expired, undispatched attempt can be reclaimed while attempts remain.
-- A possibly dispatched VLM call must instead become terminal and reconcilable.
CREATE FUNCTION oam_settle_expired_pdf_work() RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $function$
    WITH expired AS (
        SELECT w.tenant_id,w.user_id,w.work_unit_id,w.operation_id,w.fence,
               (a.disposition='unknown_external_outcome') AS ambiguous
        FROM public.work_units w
        JOIN public.operations o USING (tenant_id,user_id,operation_id)
        JOIN public.attempts a ON (a.tenant_id,a.user_id,a.work_unit_id,a.fence)=
                                  (w.tenant_id,w.user_id,w.work_unit_id,w.fence)
        WHERE w.stage='convert_pdf_page' AND o.kind='convert_pdf_page'
          AND w.status='running' AND w.lease_expires_at<=clock_timestamp()
          AND o.status IN ('accepted','running') AND o.cancellation_revision=0
          AND (w.attempts_remaining=0 OR a.disposition='unknown_external_outcome')
        ORDER BY w.lease_expires_at,w.work_unit_id
        FOR UPDATE OF o,w SKIP LOCKED LIMIT 32
    ), settled AS (
        UPDATE public.work_units w SET status='failed_terminal',owner_id=NULL,lease_expires_at=NULL,
            updated_at=clock_timestamp()
        FROM expired e
        WHERE (w.tenant_id,w.user_id,w.work_unit_id)=(e.tenant_id,e.user_id,e.work_unit_id)
        RETURNING e.*
    ), attempts AS (
        UPDATE public.attempts a SET disposition=CASE WHEN s.ambiguous
            THEN a.disposition ELSE 'failed' END,
            finished_at=clock_timestamp(),usage=COALESCE(a.usage,CASE WHEN s.ambiguous
            THEN '{"coverage":"unavailable"}'::jsonb ELSE
                '{"coverage":"complete","input_tokens":0,"output_tokens":0,"total_tokens":0,"reasoning_tokens":0}'::jsonb END)
        FROM settled s
        WHERE (a.tenant_id,a.user_id,a.work_unit_id,a.fence)=
              (s.tenant_id,s.user_id,s.work_unit_id,s.fence)
          AND a.disposition IN ('claimed','unknown_external_outcome')
        RETURNING a.tenant_id,a.user_id,a.work_unit_id,a.usage
    )
    UPDATE public.operations o SET status='failed_terminal',updated_at=clock_timestamp(),
        stage_state=stage_state||jsonb_build_object(
            'error',CASE WHEN s.ambiguous THEN 'PdfConversionNeedsReconciliation'
                         ELSE 'PdfConversionLeaseExpired' END,
            'retryable',NOT s.ambiguous,
            'usage',COALESCE(a.usage,o.stage_state->'usage','{"coverage":"unavailable"}'::jsonb))
    FROM settled s LEFT JOIN attempts a USING (tenant_id,user_id,work_unit_id)
    WHERE (o.tenant_id,o.user_id,o.operation_id)=(s.tenant_id,s.user_id,s.operation_id);
$function$;
ALTER FUNCTION oam_settle_expired_pdf_work() OWNER TO oam_queue_owner;
REVOKE ALL ON FUNCTION oam_settle_expired_pdf_work() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_settle_expired_pdf_work() TO oam_queue;
