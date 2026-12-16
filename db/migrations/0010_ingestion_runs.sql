CREATE TABLE IF NOT EXISTS ingestion_runs (
    seq BIGSERIAL NOT NULL,
    run_id UUID PRIMARY KEY,
    source TEXT NOT NULL CHECK (source = 'meeting-minutes'),
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'partial', 'failure')),
    stage INTEGER,
    reason_code TEXT,
    error_type TEXT,
    attempts INTEGER NOT NULL CHECK (attempts BETWEEN 0 AND 3),
    finished_at TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (
        (outcome = 'success' AND stage IS NULL AND reason_code IS NULL)
        OR (outcome IN ('partial', 'failure')
            AND stage IS NOT NULL AND stage BETWEEN 1 AND 5
            AND reason_code IS NOT NULL AND btrim(reason_code) <> '')
    ),
    CHECK (outcome = 'failure' OR error_type IS NULL)
);

CREATE INDEX IF NOT EXISTS ingestion_runs_source_seq_idx ON ingestion_runs (source, seq);
