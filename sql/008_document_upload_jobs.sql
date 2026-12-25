-- polymer-kb persistent multi-worker document upload job ledger (W13-03).
-- Idempotent: safe to re-run. Never modifies sql/001..007.

CREATE TABLE IF NOT EXISTS document_upload_jobs (
    job_id VARCHAR(64) PRIMARY KEY,
    status VARCHAR(24) NOT NULL CHECK (
        status IN ('queued', 'parsing', 'ingesting', 'syncing', 'completed', 'failed')
    ),
    file_name VARCHAR(256) NOT NULL,
    doc_type VARCHAR(32) NOT NULL CHECK (
        doc_type IN ('TDS', 'PAPER', 'PATENT', 'PROJECT_REPORT')
    ),
    polymer_family VARCHAR(32) NOT NULL,
    scope_tag VARCHAR(128) NOT NULL,
    parser_backend VARCHAR(32) CHECK (
        parser_backend IS NULL OR parser_backend IN ('mineru', 'pypdf_fallback')
    ),
    doc_id VARCHAR(64),
    blocks_count INTEGER NOT NULL DEFAULT 0 CHECK (blocks_count >= 0),
    properties_count INTEGER NOT NULL DEFAULT 0 CHECK (properties_count >= 0),
    outbox_enqueued INTEGER NOT NULL DEFAULT 0 CHECK (outbox_enqueued >= 0),
    synced_chunks INTEGER NOT NULL DEFAULT 0 CHECK (synced_chunks >= 0),
    warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    error TEXT,
    worker_id VARCHAR(128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_doc_upload_jobs_scope_created
    ON document_upload_jobs (scope_tag, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_doc_upload_jobs_active_status
    ON document_upload_jobs (status, updated_at)
    WHERE status IN ('queued', 'parsing', 'ingesting', 'syncing');
