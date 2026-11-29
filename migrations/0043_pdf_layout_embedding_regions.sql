ALTER TABLE resource_page_embeddings ADD COLUMN layout jsonb;

ALTER TABLE resource_page_embeddings ADD CONSTRAINT resource_page_embedding_layout_kind
    CHECK (layout IS NULL OR kind = 'unit');
