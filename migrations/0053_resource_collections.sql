-- Unpublished revisions reuse ordinary source/version eligibility for visibility.
CREATE TABLE resource_candidates (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    source_id text NOT NULL,
    source_version integer NOT NULL,
    predecessor_version integer,
    operation_id text NOT NULL,
    PRIMARY KEY (tenant_id,user_id,source_id,source_version),
    UNIQUE (tenant_id,user_id,operation_id),
    FOREIGN KEY (tenant_id,user_id,source_id,source_version)
        REFERENCES source_versions(tenant_id,user_id,source_id,source_version) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id,user_id,operation_id)
        REFERENCES operations(tenant_id,user_id,operation_id) ON DELETE CASCADE
);
ALTER TABLE resource_candidates ENABLE ROW LEVEL SECURITY;
ALTER TABLE resource_candidates FORCE ROW LEVEL SECURITY;
CREATE POLICY resource_candidates_user_policy ON resource_candidates
    FOR ALL TO oam_content USING (oam_user_visible(tenant_id,user_id))
    WITH CHECK (oam_user_visible(tenant_id,user_id));
GRANT SELECT,INSERT,UPDATE,DELETE ON resource_candidates TO oam_content;
