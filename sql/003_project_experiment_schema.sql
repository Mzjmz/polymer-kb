-- polymer-kb L5 project experiment schema (Wave 6).
-- Idempotent and non-destructive: widens raw_documents.scope_tag safely by
-- recreating v_searchable_properties as an ordinary view (relkind = 'v'),
-- extends raw_documents.doc_type, and creates the 5 L5 experiment tables.

-- 1. Safely widen raw_documents.scope_tag from VARCHAR(32) to VARCHAR(64).
-- v_searchable_properties depends on raw_documents.scope_tag, so it must be
-- dropped before ALTER COLUMN TYPE and recreated with the exact 001 definition.
DROP VIEW IF EXISTS v_searchable_properties;
ALTER TABLE raw_documents ALTER COLUMN scope_tag TYPE VARCHAR(64);
CREATE OR REPLACE VIEW v_searchable_properties AS
SELECT mp.*, rd.scope_tag, rd.doc_revision, mg.canonical_grade, mg.polymer_family, mg.manufacturer
FROM material_properties mp
JOIN raw_documents rd ON mp.doc_id = rd.doc_id
JOIN material_grades mg ON mp.grade_id = mg.grade_id
WHERE mp.review_status IN ('auto_approved', 'approved')
  AND mp.conflict_group_id IS NULL
  AND mp.is_latest_revision = TRUE
  AND mp.value_role <> 'unspecified';

-- 2. Extend raw_documents.doc_type CHECK constraint for experiment documents.
ALTER TABLE raw_documents DROP CONSTRAINT IF EXISTS chk_rd_doc_type;
ALTER TABLE raw_documents ADD CONSTRAINT chk_rd_doc_type CHECK (
    doc_type IN ('TDS', 'PAPER', 'PATENT', 'LAB_EXPERIMENT', 'PROJECT_REPORT')
);

-- 3. L5 Project Experiment Tables.
CREATE TABLE IF NOT EXISTS research_projects (
    project_id VARCHAR(64) PRIMARY KEY,
    project_code VARCHAR(48) NOT NULL UNIQUE,
    scope_tag VARCHAR(64) NOT NULL UNIQUE,
    title TEXT NOT NULL,
    polymer_family VARCHAR(32) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    target_spec_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    constraints_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_rp_polymer_family CHECK (
        polymer_family IN (
            'PA66', 'PC', 'EPOXY', 'MULTI',
            'PA6', 'PLA', 'PEEK', 'TPU', 'PU', 'PSU', 'PBAT',
            'PET', 'PE', 'PP', 'PI', 'PDMS', 'PVDF'
        )
    ),
    CONSTRAINT chk_rp_status CHECK (
        status IN ('active', 'completed', 'archived')
    ),
    CONSTRAINT chk_rp_scope_tag CHECK (scope_tag LIKE 'project:%')
);

CREATE TABLE IF NOT EXISTS experiment_runs (
    run_id VARCHAR(64) PRIMARY KEY,
    project_id VARCHAR(64) NOT NULL
        REFERENCES research_projects (project_id) ON DELETE CASCADE,
    run_code VARCHAR(64) NOT NULL,
    parent_run_id VARCHAR(64)
        REFERENCES experiment_runs (run_id) ON DELETE SET NULL,
    doc_id VARCHAR(64) NOT NULL
        REFERENCES raw_documents (doc_id) ON DELETE CASCADE,
    grade_id VARCHAR(64) NOT NULL
        REFERENCES material_grades (grade_id) ON DELETE RESTRICT,
    run_date DATE,
    operator VARCHAR(100),
    hypothesis_text TEXT,
    overall_status VARCHAR(20) NOT NULL DEFAULT 'completed',
    changed_variables_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (project_id, run_code),
    CONSTRAINT chk_eruns_overall_status CHECK (
        overall_status IN (
            'passed', 'partial', 'failed', 'aborted', 'pending_test', 'completed'
        )
    ),
    CONSTRAINT chk_eruns_no_self_parent CHECK (
        parent_run_id IS NULL OR parent_run_id <> run_id
    )
);

CREATE TABLE IF NOT EXISTS formulation_components (
    component_id BIGSERIAL PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL
        REFERENCES experiment_runs (run_id) ON DELETE CASCADE,
    component_role VARCHAR(32) NOT NULL,
    material_name VARCHAR(160) NOT NULL,
    grade_ref_id VARCHAR(64)
        REFERENCES material_grades (grade_id) ON DELETE SET NULL,
    amount_value DOUBLE PRECISION NOT NULL,
    amount_unit VARCHAR(16) NOT NULL,
    lot_no VARCHAR(64),
    notes TEXT,
    CONSTRAINT chk_fc_component_role CHECK (
        component_role IN (
            'matrix', 'filler', 'flame_retardant', 'toughener',
            'compatibilizer', 'antioxidant', 'lubricant', 'curing_agent',
            'catalyst', 'nucleating_agent', 'other'
        )
    ),
    CONSTRAINT chk_fc_amount_nonneg CHECK (amount_value >= 0),
    CONSTRAINT chk_fc_amount_unit CHECK (
        amount_unit IN ('wt%', 'phr', 'mol%', 'vol%', 'g')
    )
);

CREATE TABLE IF NOT EXISTS process_parameters (
    param_id BIGSERIAL PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL
        REFERENCES experiment_runs (run_id) ON DELETE CASCADE,
    stage VARCHAR(32) NOT NULL,
    param_name_std VARCHAR(64) NOT NULL,
    param_name_raw VARCHAR(160),
    raw_value_str VARCHAR(255) NOT NULL,
    si_value DOUBLE PRECISION,
    si_unit VARCHAR(32),
    raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT chk_pp_stage CHECK (
        stage IN (
            'drying', 'compounding', 'injection', 'molding',
            'annealing', 'curing', 'post_curing', 'other'
        )
    )
);

CREATE TABLE IF NOT EXISTS experiment_outcomes (
    outcome_id BIGSERIAL PRIMARY KEY,
    run_id VARCHAR(64) NOT NULL
        REFERENCES experiment_runs (run_id) ON DELETE CASCADE,
    block_id VARCHAR(110)
        REFERENCES parsed_blocks (block_id) ON DELETE SET NULL,
    outcome_type VARCHAR(32) NOT NULL,
    severity VARCHAR(16) NOT NULL DEFAULT 'info',
    failure_category VARCHAR(32),
    summary_text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_eo_outcome_type CHECK (
        outcome_type IN (
            'observation', 'failure_mode', 'characterization_note', 'next_step_note'
        )
    ),
    CONSTRAINT chk_eo_severity CHECK (
        severity IN ('info', 'warning', 'blocker')
    ),
    CONSTRAINT chk_eo_failure_category CHECK (
        failure_category IS NULL OR failure_category IN (
            'dispersion_poor', 'thermal_degradation', 'blooming_migration',
            'process_instability', 'brittle_fracture', 'warpage_shrinkage',
            'curing_defect', 'other'
        )
    )
);

CREATE INDEX IF NOT EXISTS idx_eruns_project
    ON experiment_runs (project_id);

CREATE INDEX IF NOT EXISTS idx_eruns_parent
    ON experiment_runs (parent_run_id);

CREATE INDEX IF NOT EXISTS idx_eruns_doc
    ON experiment_runs (doc_id);

CREATE INDEX IF NOT EXISTS idx_fc_run
    ON formulation_components (run_id);

CREATE INDEX IF NOT EXISTS idx_pp_run
    ON process_parameters (run_id);

CREATE INDEX IF NOT EXISTS idx_eo_run
    ON experiment_outcomes (run_id);

CREATE INDEX IF NOT EXISTS idx_eo_severity
    ON experiment_outcomes (severity);
