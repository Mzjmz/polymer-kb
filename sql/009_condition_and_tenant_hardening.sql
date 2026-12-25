-- Wave 14-A (P0-6): Structured condition columns, tenant-scoped aliases, and view extension.
-- Idempotent and non-destructive for new/active v2+ databases.
-- DO NOT run against frozen v1 database (`polymer_kb`); runtime SQL/Python remains
-- dual-compatible with schemas both with and without this migration.

-- 1. Structured MFR load (kg) and shrinkage/anisotropy direction columns.
ALTER TABLE material_properties
    ADD COLUMN IF NOT EXISTS condition_load_kg DOUBLE PRECISION;

ALTER TABLE material_properties
    ADD COLUMN IF NOT EXISTS condition_direction VARCHAR(24);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_mp_condition_load_kg'
          AND conrelid = 'material_properties'::regclass
    ) THEN
        ALTER TABLE material_properties
            ADD CONSTRAINT chk_mp_condition_load_kg
            CHECK (condition_load_kg IS NULL OR condition_load_kg > 0);
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_mp_condition_direction'
          AND conrelid = 'material_properties'::regclass
    ) THEN
        ALTER TABLE material_properties
            ADD CONSTRAINT chk_mp_condition_direction
            CHECK (
                condition_direction IS NULL
                OR condition_direction IN ('MD', 'TD', 'ISO')
            );
    END IF;
END $$;

-- 2. Tenant-scoped entity alias lookup column and composite index.
ALTER TABLE entity_aliases
    ADD COLUMN IF NOT EXISTS scope_tag VARCHAR(128) NOT NULL DEFAULT 'public';

CREATE INDEX IF NOT EXISTS idx_ea_scope_alias
    ON entity_aliases (scope_tag, alias_normalized);

-- 3. Extend v_searchable_properties in place.
-- PostgreSQL requires existing columns to remain in their exact original positions
-- (columns 1..50 from sql/001 + sql/003). New columns are appended at positions 51..52.
CREATE OR REPLACE VIEW v_searchable_properties AS
SELECT
    mp.prop_id,
    mp.doc_id,
    mp.block_id,
    mp.grade_id,
    mp.property_category,
    mp.property_name_std,
    mp.property_name_raw,
    mp.value_role,
    mp.raw_value_str,
    mp.raw_unit,
    mp.value_relation,
    mp.si_lower,
    mp.si_lower_inclusive,
    mp.si_upper,
    mp.si_upper_inclusive,
    mp.is_approximate,
    mp.si_unit,
    mp.enum_value_std,
    mp.test_standard_raw,
    mp.test_standard_family,
    mp.specimen_code,
    mp.condition_state,
    mp.condition_temp_c,
    mp.condition_humidity_pct,
    mp.condition_frequency_hz,
    mp.condition_thickness_mm,
    mp.condition_load_mpa,
    mp.condition_extra_json,
    mp.source_row_idx,
    mp.source_col_idx,
    mp.bound_col_header,
    mp.bound_footnote_markers,
    mp.condition_provenance_json,
    mp.evidence_quote,
    mp.evidence_page,
    mp.evidence_bbox,
    mp.trust_level,
    mp.review_status,
    mp.conflict_group_id,
    mp.is_latest_revision,
    mp.verifier_report_json,
    mp.llm_self_note,
    mp.extraction_meta_json,
    mp.created_at,
    mp.updated_at,
    rd.scope_tag,
    rd.doc_revision,
    mg.canonical_grade,
    mg.polymer_family,
    mg.manufacturer,
    mp.condition_load_kg,
    mp.condition_direction
FROM material_properties mp
JOIN raw_documents rd ON mp.doc_id = rd.doc_id
JOIN material_grades mg ON mp.grade_id = mg.grade_id
WHERE mp.review_status IN ('auto_approved', 'approved')
  AND mp.conflict_group_id IS NULL
  AND mp.is_latest_revision = TRUE
  AND mp.value_role <> 'unspecified';
