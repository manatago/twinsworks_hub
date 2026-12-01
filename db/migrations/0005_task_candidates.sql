CREATE TABLE IF NOT EXISTS task_candidates (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id UUID NOT NULL REFERENCES documents(id),
    item_key TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    owner_identity_id UUID REFERENCES identities(id),
    project TEXT NOT NULL DEFAULT '',
    due_at TIMESTAMPTZ,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'held', 'dismissed', 'confirmed')),
    task_id UUID REFERENCES tasks(id),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(document_id, item_key),
    CHECK ((state = 'confirmed') = (task_id IS NOT NULL))
);
