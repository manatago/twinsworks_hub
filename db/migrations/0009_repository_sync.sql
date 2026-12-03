-- One atomic snapshot, including the queue cursors that produced it.
CREATE TABLE IF NOT EXISTS project_repository_sync (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    repositories jsonb NOT NULL DEFAULT '[]',
    requested bigint NOT NULL DEFAULT 1,
    claimed bigint NOT NULL DEFAULT 0,
    completed bigint NOT NULL DEFAULT 0,
    synced_at timestamptz,
    last_seen timestamptz,
    failed boolean NOT NULL DEFAULT false,
    CHECK (requested >= claimed AND claimed >= completed)
);
INSERT INTO project_repository_sync (singleton) VALUES (true) ON CONFLICT DO NOTHING;
