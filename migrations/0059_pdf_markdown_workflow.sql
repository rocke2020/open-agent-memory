ALTER TABLE source_versions
    ADD COLUMN pdf_markdown_method text,
    ADD COLUMN pdf_markdown_page_count integer,
    ADD COLUMN pdf_replacement_id text,
    ADD COLUMN pdf_replacement_method text,
    ADD COLUMN pdf_replacement_page integer,
    ADD CONSTRAINT pdf_markdown_plan_check CHECK (
        (pdf_markdown_method IS NULL OR pdf_markdown_method IN ('local','vlm','mineru'))
        AND (pdf_markdown_page_count IS NULL OR pdf_markdown_page_count > 0)
        AND (media_type='application/pdf' OR (pdf_markdown_method IS NULL
            AND pdf_markdown_page_count IS NULL AND pdf_replacement_id IS NULL))
        AND ((pdf_replacement_id IS NULL) = (pdf_replacement_method IS NULL))
        AND (pdf_replacement_method IS NULL OR pdf_replacement_method IN ('local','vlm','mineru'))
        AND (pdf_replacement_id IS NULL OR pdf_markdown_page_count IS NOT NULL)
        AND (pdf_replacement_page IS NULL OR (pdf_replacement_id IS NOT NULL
            AND pdf_replacement_page BETWEEN 1 AND pdf_markdown_page_count))
    );

ALTER TABLE pdf_page_renditions
    DROP CONSTRAINT pdf_page_renditions_method_check,
    ADD CONSTRAINT pdf_page_renditions_method_check CHECK (method IN ('local','vlm','mineru')),
    ADD COLUMN is_current boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT pdf_current_rendition_body_check CHECK (NOT is_current OR markdown IS NOT NULL);
CREATE UNIQUE INDEX pdf_current_page_rendition ON pdf_page_renditions
    (tenant_id,user_id,source_id,source_version,page_number) WHERE is_current;

-- Automatically accepted uploads retain the same scoped write authority as source intake.
CREATE FUNCTION oam_pdf_writer_is_active(p_tenant text,p_user text,p_principal text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $function$
    SELECT p_tenant=NULLIF(current_setting('oam.tenant_id',true),'')
       AND p_user=NULLIF(current_setting('oam.user_id',true),'')
       AND EXISTS (SELECT 1 FROM public.tenants WHERE tenant_id=p_tenant AND state='active')
       AND public.oam_authorize_user(p_tenant,p_principal,p_user,'resource:write')
$function$;
ALTER FUNCTION oam_pdf_writer_is_active(text,text,text) OWNER TO oam_auth_owner;
REVOKE ALL ON FUNCTION oam_pdf_writer_is_active(text,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION oam_pdf_writer_is_active(text,text,text) TO oam_content;
