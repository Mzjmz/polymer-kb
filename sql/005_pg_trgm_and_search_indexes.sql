-- polymer-kb pg_trgm extension and search indexes (Wave 9B W9-04).
-- Idempotent: safe to re-run. Never modifies sql/001..004.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX IF NOT EXISTS idx_material_grades_canonical_trgm
    ON material_grades USING gin (canonical_grade gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_entity_aliases_text_trgm
    ON entity_aliases USING gin (alias_text gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_material_properties_grade_doc
    ON material_properties (grade_id, doc_id);
