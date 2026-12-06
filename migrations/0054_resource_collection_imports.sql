CREATE TABLE resource_collection_members (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    operation_id text NOT NULL,
    child_key text NOT NULL,
    source_id text NOT NULL,
    original_bytes bytea NOT NULL,
    media_type text NOT NULL,
    filename text NOT NULL,
    content_sha256 text NOT NULL,
    child_operation_id text,
    outcome text NOT NULL DEFAULT 'pending',
    error text,
    PRIMARY KEY (tenant_id,user_id,operation_id,child_key),
    FOREIGN KEY (tenant_id,user_id,operation_id)
        REFERENCES operations(tenant_id,user_id,operation_id) ON DELETE CASCADE
);
ALTER TABLE resource_collection_members ENABLE ROW LEVEL SECURITY;
ALTER TABLE resource_collection_members FORCE ROW LEVEL SECURITY;
CREATE POLICY resource_collection_members_user_policy ON resource_collection_members
    FOR ALL TO oam_content USING (oam_user_visible(tenant_id,user_id))
    WITH CHECK (oam_user_visible(tenant_id,user_id));
GRANT SELECT,INSERT,UPDATE,DELETE ON resource_collection_members TO oam_content;
