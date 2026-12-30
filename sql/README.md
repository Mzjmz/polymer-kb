# `polymer-kb` SQL Migrations

## Byte-Immutability Rule (`sql/001` – `sql/011`)

`sql/001_init_schema.sql` through `sql/011_corpus_generations.sql` are **byte-for-byte immutable**.

`src/polymer_kb/db/migrate.py` stores the SHA-256 checksum of every applied migration in `schema_migrations`. Modifying even a single byte (including comments or whitespace) in `sql/001..011` triggers `MigrationChecksumError` and halts migrations.

Never edit, reformat, or change line endings of `sql/001..011`. Always express schema changes as a new numbered migration file.

## Migration Overview

| File | Scope | Status in Headless RAG v2.0 |
| --- | --- | --- |
| `001_init_schema.sql` | Core RAG schema (`raw_documents`, `parsed_blocks`, `material_grades`, `material_properties`, `entity_aliases`, `entity_relations`, `milvus_sync_outbox`, `review_queue`, `v_searchable_properties`, etc.) | Active (immutable) |
| `002_expand_polymer_families.sql` | Polymer family enum/constraint expansion | Active (immutable) |
| `003_project_experiment_schema.sql` | Widens `raw_documents.scope_tag` & `doc_type`, and creates the 5 L5 project/experiment tables (`research_projects`, `experiment_runs`, `formulation_components`, `process_parameters`, `experiment_outcomes`) | Legacy tables moved to `polymer-studio` (`lab-tools` / `studio-core`); file immutable |
| `004_support_plus_minus_values.sql` | Plus/minus property value support | Active (immutable) |
| `005_pg_trgm_and_search_indexes.sql` | `pg_trgm` extension and search indexes | Active (immutable) |
| `006_answer_feedback.sql` | Creates `answer_feedback` table | Legacy table moved to `polymer-studio` (`studio-core`); file immutable |
| `007_expand_commercial_ontology.sql` | Commercial polymer ontology expansion (also updated `chk_rp_polymer_family` on `research_projects`) | Active (immutable) |
| `008_document_upload_jobs.sql` | Creates `document_upload_jobs` queue table | Active (immutable) |
| `009_condition_and_tenant_hardening.sql` | Test-condition and tenant isolation hardening | Active (immutable) |
| `010_commercial_property_expansion.sql` | Commercial property vocabulary expansion | Active (immutable) |
| `011_corpus_generations.sql` | `corpus_generations` counter table and `trg_cg_*` triggers | Active (immutable) |
| `012_archive_legacy_studio_tables.sql` | Idempotently drops the 6 legacy tables (`answer_feedback`, `experiment_outcomes`, `process_parameters`, `formulation_components`, `experiment_runs`, `research_projects`) and their exclusive indexes | Opt-in cleanup for isolated upgraded v2 databases only |

## Executing `012_archive_legacy_studio_tables.sql`

> **CRITICAL:** **NEVER** run `012_archive_legacy_studio_tables.sql` against the frozen baseline database `polymer_kb` (v1).

`polymer-kb db migrate` / `polymer_kb.db.migrate.apply_migrations()` **skip `012` by default** (`OPT_IN_MIGRATIONS`). To execute `012` intentionally on an isolated upgraded v2 database, you must explicitly pass `--apply-archive-012` (or `apply_archive_012=True`). In addition, `012` itself starts with a SQL-level `DO $$` guard checking `lower(current_database()) IN ('polymer_kb')` and raising an exception before any `DROP` runs.

Run `012` **only** on an isolated upgraded database after **all** of the following preconditions are met:

1. A verified backup (`pg_dump -Fc` + SHA-256 + `pg_restore --list`) of the source database has been completed.
2. `polymer-studio/services/lab-tools` has completed lossless ETL of all historical project, experiment, and feedback records out of `polymer-kb`.
3. Cross-database reconciliation confirms `total_diff = 0`.
4. Target database name is verified to be an upgraded v2 database (not `polymer_kb`).

All statements in `012` use `IF EXISTS` and are safe to re-run. Pure RAG tables (`raw_documents`, `parsed_blocks`, `material_grades`, `material_properties`, `entity_aliases`, `entity_relations`, `review_queue`, `document_upload_jobs`, `milvus_sync_outbox`, `corpus_generations`), `v_searchable_properties`, and all `trg_cg_*` triggers are untouched.

`raw_documents.scope_tag` (`VARCHAR(64)`) and `raw_documents.doc_type` values (`LAB_EXPERIMENT`, `PROJECT_REPORT`) added by `003` are intentionally preserved for backward compatibility with existing document rows and historical references.
