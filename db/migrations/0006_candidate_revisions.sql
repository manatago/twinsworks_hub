ALTER TABLE task_candidates
    ADD COLUMN IF NOT EXISTS source_revision TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS reviewed_source JSONB,
    ADD COLUMN IF NOT EXISTS latest_source JSONB,
    ADD COLUMN IF NOT EXISTS proposed_changes JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS created_target BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS suggested_task_ids UUID[];
