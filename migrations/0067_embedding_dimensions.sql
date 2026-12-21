-- Only a fresh database can request a wider embedding. The migration runner
-- checks any existing index_settings row before applying pending migrations.
ALTER TABLE index_settings
    DROP CONSTRAINT index_settings_embedding_dimensions_check,
    ADD CHECK (embedding_dimensions BETWEEN 1 AND 16000);

DO $$
BEGIN
    IF __OAM_EMBEDDING_DIMENSIONS__ > 2000 THEN
        -- Replace the empty bootstrap index from 0002. Page vectors already
        -- have the requested width from 0042 and remain exact.
        DROP INDEX search_units_embedding;
        ALTER TABLE search_units ALTER COLUMN embedding TYPE vector(__OAM_EMBEDDING_DIMENSIONS__);
        UPDATE index_settings SET embedding_dimensions = __OAM_EMBEDDING_DIMENSIONS__;
        IF __OAM_EMBEDDING_DIMENSIONS__ <= 4000 THEN
            CREATE INDEX search_units_embedding ON search_units USING hnsw
                ((embedding::halfvec(__OAM_EMBEDDING_DIMENSIONS__)) halfvec_cosine_ops);
        END IF;
    END IF;
END $$;
