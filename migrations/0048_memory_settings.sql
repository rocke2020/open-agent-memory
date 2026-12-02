CREATE TABLE memory_settings (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    overrides jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(overrides) = 'object')
);
INSERT INTO memory_settings DEFAULT VALUES;
GRANT SELECT, UPDATE (revision, overrides) ON memory_settings TO oam_api;
