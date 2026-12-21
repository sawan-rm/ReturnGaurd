-- Runs once when the Postgres container first starts
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

ALTER TABLE decisions DROP CONSTRAINT IF EXISTS decisions_return_id_key;

ALTER TABLE decisions ADD COLUMN IF NOT EXISTS prev_hash VARCHAR(64);
ALTER TABLE returns ADD COLUMN IF NOT EXISTS started_processing_at TIMESTAMPTZ;

DO $$ BEGIN RAISE NOTICE 'ReturnGuard DB initialized ✓'; END $$;
