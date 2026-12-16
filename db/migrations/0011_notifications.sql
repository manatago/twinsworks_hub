BEGIN;

CREATE TABLE IF NOT EXISTS candidate_events (
    id BIGSERIAL PRIMARY KEY,
    candidate_id UUID NOT NULL REFERENCES task_candidates(id),
    document_id UUID NOT NULL REFERENCES documents(id),
    kind TEXT NOT NULL CHECK (kind IN ('added', 'changed')),
    document_title TEXT NOT NULL,
    candidate_title TEXT NOT NULL,
    owner_name TEXT,
    changed_fields TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    notification_seq BIGINT
);

CREATE INDEX IF NOT EXISTS candidate_events_pending_idx
    ON candidate_events (id) WHERE notification_seq IS NULL;

CREATE TABLE IF NOT EXISTS notifications (
    seq BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN (
        'candidates', 'run_problem', 'run_stale', 'run_reminder', 'run_recovered', 'test'
    )),
    message TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_state (
    id BOOLEAN PRIMARY KEY DEFAULT true CHECK (id),
    last_run_seq BIGINT NOT NULL,
    monitor_started_at TIMESTAMPTZ NOT NULL,
    last_success_at TIMESTAMPTZ,
    reports_since_success INTEGER NOT NULL DEFAULT 0,
    problem_open BOOLEAN NOT NULL DEFAULT false,
    problem_since TIMESTAMPTZ,
    problem_count INTEGER NOT NULL DEFAULT 0,
    problem_outcome TEXT,
    problem_stage INTEGER,
    problem_reason TEXT,
    stale_open BOOLEAN NOT NULL DEFAULT false,
    stale_since TIMESTAMPTZ,
    last_status_notice_at TIMESTAMPTZ
);

INSERT INTO notification_state (id, last_run_seq, monitor_started_at)
SELECT true, COALESCE((SELECT max(seq) FROM ingestion_runs), 0), now()
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS notification_reads (
    id BIGSERIAL PRIMARY KEY,
    agent_name TEXT,
    read_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    after_seq BIGINT NOT NULL,
    last_seq BIGINT
);

COMMIT;
