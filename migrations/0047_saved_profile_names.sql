ALTER TABLE profile_refresh_policies ADD COLUMN name text;

CREATE UNIQUE INDEX profile_refresh_policies_unique_name
    ON profile_refresh_policies (tenant_id, user_id, (normalize(COALESCE(name, profile_id)) COLLATE "C"));
