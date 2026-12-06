ALTER TABLE resource_collection_members ADD COLUMN provenance jsonb NOT NULL DEFAULT '{}'::jsonb;
