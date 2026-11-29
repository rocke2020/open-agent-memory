CREATE TABLE resource_page_embeddings (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    evidence_id text NOT NULL,
    generation_id text NOT NULL,
    page integer NOT NULL,
    kind text NOT NULL,
    ordinal integer NOT NULL,
    embedding vector(__OAM_EMBEDDING_DIMENSIONS__) NOT NULL,
    PRIMARY KEY (tenant_id,user_id,evidence_id,generation_id,page,kind,ordinal),
    FOREIGN KEY (tenant_id,user_id,evidence_id)
        REFERENCES evidence(tenant_id,user_id,evidence_id) ON DELETE CASCADE,
    CHECK (
        (kind='text' AND page=0 AND ordinal=0)
        OR (kind='image' AND page>0 AND ordinal=0)
        OR (kind='unit' AND page>0 AND ordinal>=0)
    )
);

ALTER TABLE resource_page_embeddings ENABLE ROW LEVEL SECURITY;
ALTER TABLE resource_page_embeddings FORCE ROW LEVEL SECURITY;
CREATE POLICY resource_page_embeddings_user_policy ON resource_page_embeddings
    FOR ALL TO oam_content USING (oam_user_visible(tenant_id,user_id))
    WITH CHECK (oam_user_visible(tenant_id,user_id));
GRANT SELECT,INSERT,UPDATE,DELETE ON resource_page_embeddings TO oam_content;
