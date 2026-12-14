-- The existing users row supplies the tenant/user identity and forced RLS.
ALTER TABLE users
    ADD COLUMN retrieval_revision bigint NOT NULL DEFAULT 0,
    ADD COLUMN retrieval_overrides jsonb NOT NULL DEFAULT '{}'::jsonb;
