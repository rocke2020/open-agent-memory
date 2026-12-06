-- Fail if forced row-level security would hide any resource from the backfill.
SET LOCAL row_security = off;

ALTER TABLE sources ADD COLUMN title text;

UPDATE sources SET title = source_id
WHERE input_role = 'evidence_resource' AND status = 'active';
