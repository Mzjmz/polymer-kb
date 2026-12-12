-- polymer-kb L1-L4 schema (PRD v2.5 §3.2).
-- Idempotent: CREATE TABLE/INDEX IF NOT EXISTS and CREATE OR REPLACE VIEW.
-- v_searchable_properties is an ordinary logical view and must stay relkind 'v'.

CREATE TABLE IF NOT EXISTS raw_documents (
    doc_id VARCHAR(64) PRIMARY KEY,
    sha256 CHAR(64) NOT NULL UNIQUE,
    revision_group_key VARCHAR(128) NOT NULL,
    doc_revision VARCHAR(32) NOT NULL,
    is_latest_revision BOOLEAN NOT NULL DEFAULT TRUE,
    doc_type VARCHAR(20) NOT NULL,
    polymer_family VARCHAR(32) NOT NULL,
    manufacturer VARCHAR(100),
    scope_tag VARCHAR(32) NOT NULL DEFAULT 'public',
    parser_fingerprint VARCHAR(64),
    parse_status VARCHAR(20) NOT NULL DEFAULT 'pending',
    milvus_synced_at TIMESTAMPTZ,
    source_url TEXT,
    file_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_rd_doc_type CHECK (doc_type IN ('TDS', 'PAPER', 'PATENT')),
    CONSTRAINT chk_rd_polymer_family CHECK (
        polymer_family IN ('PA66', 'PC', 'EPOXY', 'MULTI')
    ),
    CONSTRAINT chk_rd_parse_status CHECK (
        parse_status IN (
            'pending', 'parsed', 'extracted', 'ready_for_index', 'failed'
        )
    )
);

CREATE TABLE IF NOT EXISTS parsed_blocks (
    block_id VARCHAR(110) PRIMARY KEY,
    doc_id VARCHAR(64) NOT NULL REFERENCES raw_documents (doc_id) ON DELETE CASCADE,
    parser_run_id VARCHAR(64) NOT NULL,
    is_active_parse BOOLEAN NOT NULL DEFAULT TRUE,
    page_no INT NOT NULL,
    page_span JSONB NOT NULL DEFAULT '[]'::jsonb,
    reading_order_idx INT NOT NULL,
    block_type VARCHAR(20) NOT NULL,
    section_path TEXT,
    bbox JSONB NOT NULL DEFAULT '[]'::jsonb,
    content_text TEXT,
    content_html TEXT,
    content_latex TEXT,
    table_grid_json JSONB,
    linked_footnote_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    linked_footnote_text TEXT,
    is_cross_page_merged BOOLEAN NOT NULL DEFAULT FALSE,
    merge_audit_json JSONB,
    content_hash CHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_pb_page_no CHECK (page_no >= 1),
    CONSTRAINT chk_pb_block_type CHECK (
        block_type IN ('text', 'table', 'formula', 'footnote', 'heading')
    ),
    CONSTRAINT chk_pb_table_grid_required CHECK (
        block_type <> 'table' OR table_grid_json IS NOT NULL
    )
);

-- L4 before L3 so material_properties.grade_id can reference material_grades.
CREATE TABLE IF NOT EXISTS material_grades (
    grade_id VARCHAR(64) PRIMARY KEY,
    canonical_grade VARCHAR(128) NOT NULL UNIQUE,
    polymer_family VARCHAR(32) NOT NULL,
    manufacturer VARCHAR(100),
    base_grade_code VARCHAR(64),
    color_variant_code VARCHAR(64),
    exact_tokens TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_mg_polymer_family CHECK (
        polymer_family IN ('PA66', 'PC', 'EPOXY', 'MULTI')
    )
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    alias_id BIGSERIAL PRIMARY KEY,
    grade_id VARCHAR(64) NOT NULL REFERENCES material_grades (grade_id) ON DELETE CASCADE,
    alias_text VARCHAR(160) NOT NULL,
    alias_normalized VARCHAR(160) NOT NULL,
    alias_type VARCHAR(32) NOT NULL DEFAULT 'grade_alias',
    approved BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (alias_normalized, grade_id)
);

CREATE TABLE IF NOT EXISTS entity_relations (
    relation_id BIGSERIAL PRIMARY KEY,
    source_grade_id VARCHAR(64) NOT NULL
        REFERENCES material_grades (grade_id) ON DELETE CASCADE,
    target_grade_id VARCHAR(64) NOT NULL
        REFERENCES material_grades (grade_id) ON DELETE CASCADE,
    relation_type VARCHAR(48) NOT NULL,
    doc_id VARCHAR(64) REFERENCES raw_documents (doc_id) ON DELETE SET NULL,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS material_properties (
    prop_id VARCHAR(64) PRIMARY KEY,
    doc_id VARCHAR(64) NOT NULL REFERENCES raw_documents (doc_id) ON DELETE CASCADE,
    block_id VARCHAR(110) NOT NULL REFERENCES parsed_blocks (block_id) ON DELETE CASCADE,
    grade_id VARCHAR(64) NOT NULL REFERENCES material_grades (grade_id) ON DELETE RESTRICT,
    property_category VARCHAR(32) NOT NULL,
    property_name_std VARCHAR(64) NOT NULL,
    property_name_raw VARCHAR(255),
    value_role VARCHAR(20) NOT NULL,
    raw_value_str VARCHAR(255),
    raw_unit VARCHAR(64),
    value_relation VARCHAR(30) NOT NULL,
    si_lower DOUBLE PRECISION,
    -- NULL booleans make CHECK evaluate to NULL, which PostgreSQL treats as pass.
    si_lower_inclusive BOOLEAN NOT NULL DEFAULT TRUE,
    si_upper DOUBLE PRECISION,
    si_upper_inclusive BOOLEAN NOT NULL DEFAULT TRUE,
    is_approximate BOOLEAN NOT NULL DEFAULT FALSE,
    si_unit VARCHAR(32),
    enum_value_std VARCHAR(32),
    test_standard_raw VARCHAR(128),
    test_standard_family VARCHAR(64),
    specimen_code VARCHAR(32),
    condition_state VARCHAR(20) NOT NULL DEFAULT 'unspecified',
    condition_temp_c DOUBLE PRECISION,
    condition_humidity_pct DOUBLE PRECISION,
    condition_frequency_hz DOUBLE PRECISION,
    condition_thickness_mm DOUBLE PRECISION,
    condition_load_mpa DOUBLE PRECISION,
    condition_extra_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_row_idx INTEGER,
    source_col_idx INTEGER,
    bound_col_header TEXT,
    bound_footnote_markers JSONB NOT NULL DEFAULT '[]'::jsonb,
    condition_provenance_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    evidence_quote TEXT,
    evidence_page INTEGER,
    evidence_bbox JSONB,
    trust_level VARCHAR(20) NOT NULL,
    review_status VARCHAR(20) NOT NULL,
    conflict_group_id VARCHAR(64),
    is_latest_revision BOOLEAN NOT NULL DEFAULT TRUE,
    verifier_report_json JSONB,
    llm_self_note TEXT,
    extraction_meta_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_mp_value_role CHECK (
        value_role IN ('typical', 'nominal', 'min', 'max', 'unspecified')
    ),
    CONSTRAINT chk_mp_value_relation CHECK (
        value_relation IN (
            'exact', 'range_closed', 'gt', 'gte', 'lt', 'lte', 'approx', 'enum',
            'plus_minus_unsupported', 'bounded_open_unsupported'
        )
    ),
    CONSTRAINT chk_mp_trust_level CHECK (
        trust_level IN ('model_extracted', 'expert_verified', 'raw_fact')
    ),
    CONSTRAINT chk_mp_review_status CHECK (
        review_status IN (
            'auto_approved', 'approved', 'pending_review',
            'conflict', 'rejected', 'superseded'
        )
    ),
    CONSTRAINT chk_mp_condition_state CHECK (
        condition_state IN ('dry', 'conditioned', 'unspecified')
    ),
    CONSTRAINT chk_mp_evidence_page CHECK (
        evidence_page IS NULL OR evidence_page >= 1
    ),
    CONSTRAINT chk_mp_si_bounds_order
        CHECK (si_lower IS NULL OR si_upper IS NULL OR si_lower <= si_upper),
    CONSTRAINT chk_mp_state_trust_matrix CHECK (
        (review_status = 'auto_approved'
            AND trust_level IN ('model_extracted', 'raw_fact')
            AND conflict_group_id IS NULL
            AND value_role <> 'unspecified'
            AND value_relation NOT IN (
                'plus_minus_unsupported', 'bounded_open_unsupported'
            ))
        OR (review_status = 'approved'
            AND trust_level = 'expert_verified'
            AND conflict_group_id IS NULL
            AND value_role <> 'unspecified'
            AND value_relation NOT IN (
                'plus_minus_unsupported', 'bounded_open_unsupported'
            ))
        OR (review_status = 'pending_review'
            AND trust_level = 'model_extracted')
        OR (review_status = 'conflict'
            AND trust_level = 'model_extracted'
            AND conflict_group_id IS NOT NULL)
        OR (review_status = 'rejected'
            AND trust_level IN ('model_extracted', 'expert_verified', 'raw_fact'))
        OR (review_status = 'superseded'
            AND conflict_group_id IS NULL)
    ),
    CONSTRAINT chk_mp_searchable_value_valid CHECK (
        review_status NOT IN ('auto_approved', 'approved')
        OR (
            value_relation = 'enum'
            AND enum_value_std IS NOT NULL
            AND si_lower IS NULL
            AND si_upper IS NULL
        )
        OR (
            value_relation = 'exact'
            AND si_lower IS NOT NULL
            AND si_upper = si_lower
            AND si_lower_inclusive
            AND si_upper_inclusive
        )
        OR (
            value_relation = 'range_closed'
            AND si_lower IS NOT NULL
            AND si_upper IS NOT NULL
            AND si_lower_inclusive
            AND si_upper_inclusive
        )
        OR (
            value_relation = 'gt'
            AND si_lower IS NOT NULL
            AND NOT si_lower_inclusive
            AND si_upper IS NULL
        )
        OR (
            value_relation = 'gte'
            AND si_lower IS NOT NULL
            AND si_lower_inclusive
            AND si_upper IS NULL
        )
        OR (
            value_relation = 'lt'
            AND si_lower IS NULL
            AND si_upper IS NOT NULL
            AND NOT si_upper_inclusive
        )
        OR (
            value_relation = 'lte'
            AND si_lower IS NULL
            AND si_upper IS NOT NULL
            AND si_upper_inclusive
        )
        OR (
            value_relation = 'approx'
            AND si_lower IS NOT NULL
            AND si_upper = si_lower
            AND is_approximate
        )
    )
);

CREATE OR REPLACE VIEW v_searchable_properties AS
SELECT mp.*, rd.scope_tag, rd.doc_revision, mg.canonical_grade, mg.polymer_family, mg.manufacturer
FROM material_properties mp
JOIN raw_documents rd ON mp.doc_id = rd.doc_id
JOIN material_grades mg ON mp.grade_id = mg.grade_id
WHERE mp.review_status IN ('auto_approved', 'approved')
  AND mp.conflict_group_id IS NULL
  AND mp.is_latest_revision = TRUE
  AND mp.value_role <> 'unspecified';

CREATE TABLE IF NOT EXISTS milvus_sync_outbox (
    seq_id BIGSERIAL PRIMARY KEY,
    chunk_id VARCHAR(110) NOT NULL,
    chunk_kind VARCHAR(24) NOT NULL,
    doc_id VARCHAR(64) NOT NULL REFERENCES raw_documents (doc_id) ON DELETE CASCADE,
    grade_id VARCHAR(64) REFERENCES material_grades (grade_id) ON DELETE SET NULL,
    op_type VARCHAR(16) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    retry_count INT NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    CONSTRAINT chk_outbox_chunk_kind CHECK (
        chunk_kind IN ('parsed_chunk', 'property_card')
    ),
    CONSTRAINT chk_outbox_op_type CHECK (op_type IN ('UPSERT', 'DELETE')),
    CONSTRAINT chk_outbox_retry_count CHECK (retry_count >= 0)
);

CREATE TABLE IF NOT EXISTS review_queue (
    review_id BIGSERIAL PRIMARY KEY,
    prop_id VARCHAR(64) REFERENCES material_properties (prop_id) ON DELETE CASCADE,
    block_id VARCHAR(110) REFERENCES parsed_blocks (block_id) ON DELETE CASCADE,
    doc_id VARCHAR(64) NOT NULL REFERENCES raw_documents (doc_id) ON DELETE CASCADE,
    reason_code VARCHAR(64) NOT NULL,
    is_safe_deferral BOOLEAN NOT NULL DEFAULT FALSE,
    status VARCHAR(20) NOT NULL DEFAULT 'open',
    reviewer_note TEXT,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at TIMESTAMPTZ,
    CONSTRAINT chk_rq_status CHECK (status IN ('open', 'resolved', 'dismissed')),
    CONSTRAINT chk_rq_has_target CHECK (prop_id IS NOT NULL OR block_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS eval_runs (
    run_id VARCHAR(64) PRIMARY KEY,
    experiment_id VARCHAR(8) NOT NULL,
    git_commit_sha VARCHAR(64) NOT NULL,
    corpus_lock_sha256 CHAR(64) NOT NULL,
    dataset_sha256 CHAR(64) NOT NULL,
    metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_eval_experiment_id CHECK (
        experiment_id IN ('E0', 'E1', 'E2a', 'E2b', 'E3', 'E4a', 'E4b')
    )
);

CREATE TABLE IF NOT EXISTS eval_traces (
    trace_id BIGSERIAL PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL REFERENCES eval_runs (run_id) ON DELETE CASCADE,
    item_id VARCHAR(64),
    route_mode VARCHAR(32),
    detail_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rd_revision_group
    ON raw_documents (revision_group_key, is_latest_revision);

CREATE INDEX IF NOT EXISTS idx_pb_doc
    ON parsed_blocks (doc_id);

CREATE INDEX IF NOT EXISTS idx_ea_grade
    ON entity_aliases (grade_id);

CREATE INDEX IF NOT EXISTS idx_er_source_grade
    ON entity_relations (source_grade_id);

CREATE INDEX IF NOT EXISTS idx_er_target_grade
    ON entity_relations (target_grade_id);

CREATE INDEX IF NOT EXISTS idx_er_doc
    ON entity_relations (doc_id);

CREATE INDEX IF NOT EXISTS idx_mp_grade_doc_property
    ON material_properties (grade_id, doc_id, property_name_std);

CREATE INDEX IF NOT EXISTS idx_mp_doc_latest
    ON material_properties (doc_id, is_latest_revision);

CREATE INDEX IF NOT EXISTS idx_mp_conflict_group
    ON material_properties (conflict_group_id)
    WHERE conflict_group_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_mp_property_review
    ON material_properties (property_name_std, review_status);

CREATE INDEX IF NOT EXISTS idx_mp_block
    ON material_properties (block_id);

CREATE INDEX IF NOT EXISTS idx_outbox_chunk_seq
    ON milvus_sync_outbox (chunk_id, seq_id DESC);

CREATE INDEX IF NOT EXISTS idx_outbox_status_seq
    ON milvus_sync_outbox (status, seq_id ASC);

CREATE INDEX IF NOT EXISTS idx_outbox_doc
    ON milvus_sync_outbox (doc_id);

CREATE INDEX IF NOT EXISTS idx_rq_doc_status
    ON review_queue (doc_id, status);

CREATE INDEX IF NOT EXISTS idx_rq_prop
    ON review_queue (prop_id);

CREATE INDEX IF NOT EXISTS idx_eval_traces_run
    ON eval_traces (run_id);
