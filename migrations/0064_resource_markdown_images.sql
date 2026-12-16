CREATE TABLE resource_markdown_images (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    source_id text NOT NULL,
    source_version integer NOT NULL,
    path text NOT NULL CHECK (length(path) BETWEEN 1 AND 491),
    media_type text NOT NULL CHECK (media_type IN ('image/png','image/jpeg','image/gif','image/webp')),
    original_bytes bytea NOT NULL,
    PRIMARY KEY (tenant_id,user_id,source_id,source_version,path),
    FOREIGN KEY (tenant_id,user_id,source_id,source_version)
        REFERENCES source_versions(tenant_id,user_id,source_id,source_version) ON DELETE CASCADE
);
ALTER TABLE resource_markdown_images ENABLE ROW LEVEL SECURITY;
ALTER TABLE resource_markdown_images FORCE ROW LEVEL SECURITY;
CREATE POLICY resource_markdown_images_user_policy ON resource_markdown_images
    FOR ALL TO oam_content USING (oam_user_visible(tenant_id,user_id))
    WITH CHECK (oam_user_visible(tenant_id,user_id));
GRANT SELECT,INSERT,DELETE ON resource_markdown_images TO oam_content;
