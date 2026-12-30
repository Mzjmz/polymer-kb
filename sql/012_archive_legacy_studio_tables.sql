-- =============================================================================
-- polymer-kb Stage 3 (M2-B) — Archive & Drop Legacy Studio / L5 Tables
-- =============================================================================
--
-- WARNING: NEVER run this migration on the frozen baseline database
--          `polymer_kb` (v1)!
--
-- Preconditions (ALL must be verified before executing):
--   1. Target database is an isolated upgraded v2 database (NOT `polymer_kb`).
--   2. Verified pg_dump backup exists (SHA-256 checked, TOC validated).
--   3. `polymer-studio/services/lab-tools` has completed lossless ETL of all
--      historical project/experiment/feedback rows from this database.
--   4. Cross-database reconciliation reports `total_diff = 0`.
--
-- Scope:
--   Drops ONLY the 6 legacy tables originally created in
--   `003_project_experiment_schema.sql` and `006_answer_feedback.sql`, plus
--   the indexes exclusively attached to those tables.
--
-- Explicitly untouched (pure Headless RAG v2.0 tables, views, triggers):
--   - raw_documents (including doc_type CHECK and scope_tag VARCHAR(64))
--   - parsed_blocks
--   - material_grades
--   - material_properties
--   - entity_aliases
--   - entity_relations
--   - review_queue
--   - document_upload_jobs
--   - milvus_sync_outbox
--   - corpus_generations (and all trg_cg_* triggers/functions)
--   - v_searchable_properties
--
-- Idempotency:
--   Every statement uses `IF EXISTS` and is safe to re-run repeatedly.
--   `sql/001..011` remain byte-for-byte immutable.
-- =============================================================================

-- 0. Hard database-level guard: unconditionally refuse frozen baseline v1 DB.
DO $$
BEGIN
    IF lower(current_database()) IN ('polymer_kb') THEN
        RAISE EXCEPTION 'Refusing to run 012_archive_legacy_studio_tables.sql on frozen v1 database: %', current_database();
    END IF;
END $$;

-- 1. Drop indexes dedicated exclusively to the 6 legacy tables.
--    (No triggers exist on these tables in sql/001..011.)
DROP INDEX IF EXISTS idx_answer_feedback_scope_created;
DROP INDEX IF EXISTS idx_eo_severity;
DROP INDEX IF EXISTS idx_eo_run;
DROP INDEX IF EXISTS idx_pp_run;
DROP INDEX IF EXISTS idx_fc_run;
DROP INDEX IF EXISTS idx_eruns_doc;
DROP INDEX IF EXISTS idx_eruns_parent;
DROP INDEX IF EXISTS idx_eruns_project;

-- 2. Drop legacy tables in reverse foreign-key dependency order.
DROP TABLE IF EXISTS answer_feedback CASCADE;
DROP TABLE IF EXISTS experiment_outcomes CASCADE;
DROP TABLE IF EXISTS process_parameters CASCADE;
DROP TABLE IF EXISTS formulation_components CASCADE;
DROP TABLE IF EXISTS experiment_runs CASCADE;
DROP TABLE IF EXISTS research_projects CASCADE;
