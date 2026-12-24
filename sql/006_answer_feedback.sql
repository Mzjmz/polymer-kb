-- polymer-kb scoped answer feedback table (Stage 11.2 W11-02A).
-- Idempotent: safe to re-run. Never modifies sql/001..005.

CREATE TABLE IF NOT EXISTS answer_feedback (
    feedback_id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    scope_tag TEXT NOT NULL,
    request_id TEXT,
    query TEXT NOT NULL,
    resolved_query TEXT,
    route_mode TEXT,
    rating TEXT NOT NULL CHECK (rating IN ('up', 'down', 'flag')),
    category TEXT,
    note TEXT,
    answer_excerpt TEXT,
    citations_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    client_role TEXT
);

CREATE INDEX IF NOT EXISTS idx_answer_feedback_scope_created
    ON answer_feedback (scope_tag, created_at DESC);
