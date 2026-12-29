-- DO NOT run against frozen v1 (polymer_kb); additive v1.0 performance schema only.
--
-- Stage A Slice A1: O(1) corpus generation counter table & statement-level triggers.
-- Safe to re-run (idempotent): CREATE TABLE IF NOT EXISTS, ON CONFLICT DO NOTHING,
-- CREATE OR REPLACE FUNCTION, DROP TRIGGER IF EXISTS + CREATE TRIGGER.
--
-- PG16 trigger constraint notes:
--   * REFERENCING NEW/OLD TABLE cannot be used on multi-event triggers
--     (INSERT OR UPDATE OR DELETE) or TRUNCATE triggers.
--   * Every tracked table therefore has 4 separate statement-level triggers:
--       AFTER INSERT, AFTER UPDATE, AFTER DELETE, AFTER TRUNCATE.
--   * Bulk upserts into corpus_generations always sort distinct scope_tag values
--     with ORDER BY scope_tag to prevent concurrent upsert deadlocks.

CREATE TABLE IF NOT EXISTS corpus_generations (
    scope_tag VARCHAR(128) PRIMARY KEY,
    gen_seq BIGINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Idempotent backfill for sentinel scopes and all existing document scopes.
INSERT INTO corpus_generations (scope_tag, gen_seq, updated_at)
VALUES ('public', 1, NOW()), ('*global*', 1, NOW())
ON CONFLICT (scope_tag) DO NOTHING;

INSERT INTO corpus_generations (scope_tag, gen_seq, updated_at)
SELECT DISTINCT btrim(scope_tag), 1, NOW()
FROM raw_documents
WHERE scope_tag IS NOT NULL AND btrim(scope_tag) <> ''
ON CONFLICT (scope_tag) DO NOTHING;

-- Deadlock-safe ordered batch upsert helper.
CREATE OR REPLACE FUNCTION _bump_corpus_generations(p_scopes TEXT[])
RETURNS VOID
LANGUAGE plpgsql
AS $$
BEGIN
    IF p_scopes IS NULL OR array_length(p_scopes, 1) IS NULL THEN
        RETURN;
    END IF;

    INSERT INTO corpus_generations (scope_tag, gen_seq, updated_at)
    SELECT DISTINCT btrim(t.s) AS scope_tag, 1, NOW()
    FROM unnest(p_scopes) AS t(s)
    WHERE t.s IS NOT NULL AND btrim(t.s) <> ''
    ORDER BY scope_tag
    ON CONFLICT (scope_tag) DO UPDATE
        SET gen_seq = corpus_generations.gen_seq + 1,
            updated_at = NOW();
END;
$$;

-- ---------------------------------------------------------------------------
-- 1. raw_documents (scope_tag lives directly on the row)
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION _trg_fn_cg_raw_documents_ins()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT
        CASE
            WHEN scope_tag IS NULL OR btrim(scope_tag) = '' THEN '*global*'
            ELSE btrim(scope_tag)
        END
    )
    INTO v_scopes
    FROM new_rows;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_raw_documents_del()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT
        CASE
            WHEN scope_tag IS NULL OR btrim(scope_tag) = '' THEN '*global*'
            ELSE btrim(scope_tag)
        END
    )
    INTO v_scopes
    FROM old_rows;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_raw_documents_upd()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT s)
    INTO v_scopes
    FROM (
        SELECT CASE
            WHEN scope_tag IS NULL OR btrim(scope_tag) = '' THEN '*global*'
            ELSE btrim(scope_tag)
        END AS s
        FROM old_rows
        UNION
        SELECT CASE
            WHEN scope_tag IS NULL OR btrim(scope_tag) = '' THEN '*global*'
            ELSE btrim(scope_tag)
        END AS s
        FROM new_rows
    ) AS touched;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_global_trunc()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    PERFORM _bump_corpus_generations(ARRAY['*global*']);
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_cg_raw_documents_ins ON raw_documents;
CREATE TRIGGER trg_cg_raw_documents_ins
    AFTER INSERT ON raw_documents
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_raw_documents_ins();

DROP TRIGGER IF EXISTS trg_cg_raw_documents_upd ON raw_documents;
CREATE TRIGGER trg_cg_raw_documents_upd
    AFTER UPDATE ON raw_documents
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_raw_documents_upd();

DROP TRIGGER IF EXISTS trg_cg_raw_documents_del ON raw_documents;
CREATE TRIGGER trg_cg_raw_documents_del
    AFTER DELETE ON raw_documents
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_raw_documents_del();

DROP TRIGGER IF EXISTS trg_cg_raw_documents_trunc ON raw_documents;
CREATE TRIGGER trg_cg_raw_documents_trunc
    AFTER TRUNCATE ON raw_documents
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_trunc();

-- ---------------------------------------------------------------------------
-- 2. parsed_blocks (LEFT JOIN raw_documents; fallback '*global*' on CASCADE)
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION _trg_fn_cg_parsed_blocks_ins()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT COALESCE(NULLIF(btrim(rd.scope_tag), ''), '*global*'))
    INTO v_scopes
    FROM new_rows nr
    LEFT JOIN raw_documents rd ON rd.doc_id = nr.doc_id;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_parsed_blocks_del()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT COALESCE(NULLIF(btrim(rd.scope_tag), ''), '*global*'))
    INTO v_scopes
    FROM old_rows orw
    LEFT JOIN raw_documents rd ON rd.doc_id = orw.doc_id;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_parsed_blocks_upd()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT COALESCE(NULLIF(btrim(rd.scope_tag), ''), '*global*'))
    INTO v_scopes
    FROM (
        SELECT doc_id FROM old_rows
        UNION
        SELECT doc_id FROM new_rows
    ) AS touched
    LEFT JOIN raw_documents rd ON rd.doc_id = touched.doc_id;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_cg_parsed_blocks_ins ON parsed_blocks;
CREATE TRIGGER trg_cg_parsed_blocks_ins
    AFTER INSERT ON parsed_blocks
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_parsed_blocks_ins();

DROP TRIGGER IF EXISTS trg_cg_parsed_blocks_upd ON parsed_blocks;
CREATE TRIGGER trg_cg_parsed_blocks_upd
    AFTER UPDATE ON parsed_blocks
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_parsed_blocks_upd();

DROP TRIGGER IF EXISTS trg_cg_parsed_blocks_del ON parsed_blocks;
CREATE TRIGGER trg_cg_parsed_blocks_del
    AFTER DELETE ON parsed_blocks
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_parsed_blocks_del();

DROP TRIGGER IF EXISTS trg_cg_parsed_blocks_trunc ON parsed_blocks;
CREATE TRIGGER trg_cg_parsed_blocks_trunc
    AFTER TRUNCATE ON parsed_blocks
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_trunc();

-- ---------------------------------------------------------------------------
-- 3. material_properties (LEFT JOIN raw_documents; fallback '*global*' on CASCADE)
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION _trg_fn_cg_material_properties_ins()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT COALESCE(NULLIF(btrim(rd.scope_tag), ''), '*global*'))
    INTO v_scopes
    FROM new_rows nr
    LEFT JOIN raw_documents rd ON rd.doc_id = nr.doc_id;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_material_properties_del()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT COALESCE(NULLIF(btrim(rd.scope_tag), ''), '*global*'))
    INTO v_scopes
    FROM old_rows orw
    LEFT JOIN raw_documents rd ON rd.doc_id = orw.doc_id;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_material_properties_upd()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_scopes TEXT[];
BEGIN
    SELECT array_agg(DISTINCT COALESCE(NULLIF(btrim(rd.scope_tag), ''), '*global*'))
    INTO v_scopes
    FROM (
        SELECT doc_id FROM old_rows
        UNION
        SELECT doc_id FROM new_rows
    ) AS touched
    LEFT JOIN raw_documents rd ON rd.doc_id = touched.doc_id;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_cg_material_properties_ins ON material_properties;
CREATE TRIGGER trg_cg_material_properties_ins
    AFTER INSERT ON material_properties
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_material_properties_ins();

DROP TRIGGER IF EXISTS trg_cg_material_properties_upd ON material_properties;
CREATE TRIGGER trg_cg_material_properties_upd
    AFTER UPDATE ON material_properties
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_material_properties_upd();

DROP TRIGGER IF EXISTS trg_cg_material_properties_del ON material_properties;
CREATE TRIGGER trg_cg_material_properties_del
    AFTER DELETE ON material_properties
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_material_properties_del();

DROP TRIGGER IF EXISTS trg_cg_material_properties_trunc ON material_properties;
CREATE TRIGGER trg_cg_material_properties_trunc
    AFTER TRUNCATE ON material_properties
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_trunc();

-- ---------------------------------------------------------------------------
-- 4. entity_aliases (schema-safe: works with or without scope_tag column)
--    If 'public', NULL/blank, or no scope_tag column is involved, bump BOTH
--    'public' and '*global*' so project:* tenant caches also invalidate.
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION _trg_fn_cg_entity_aliases_ins()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_has_scope BOOLEAN;
    v_has_rows BOOLEAN;
    v_needs_global BOOLEAN := FALSE;
    v_scopes TEXT[];
BEGIN
    SELECT EXISTS (SELECT 1 FROM new_rows) INTO v_has_rows;
    IF NOT v_has_rows THEN
        RETURN NULL;
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM pg_attribute
        WHERE attrelid = TG_RELID
          AND attname = 'scope_tag'
          AND NOT attisdropped
    ) INTO v_has_scope;

    IF NOT v_has_scope THEN
        PERFORM _bump_corpus_generations(ARRAY['public', '*global*']);
        RETURN NULL;
    END IF;

    SELECT
        COALESCE(bool_or(s IS NULL OR s = '' OR s = 'public'), FALSE),
        array_agg(DISTINCT s) FILTER (WHERE s IS NOT NULL AND s <> '')
    INTO v_needs_global, v_scopes
    FROM (
        SELECT btrim(to_jsonb(nr) ->> 'scope_tag') AS s
        FROM new_rows nr
    ) AS raw_scopes;

    IF v_needs_global THEN
        v_scopes := array_cat(COALESCE(v_scopes, ARRAY[]::TEXT[]), ARRAY['public', '*global*']);
    END IF;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_entity_aliases_del()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_has_scope BOOLEAN;
    v_has_rows BOOLEAN;
    v_needs_global BOOLEAN := FALSE;
    v_scopes TEXT[];
BEGIN
    SELECT EXISTS (SELECT 1 FROM old_rows) INTO v_has_rows;
    IF NOT v_has_rows THEN
        RETURN NULL;
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM pg_attribute
        WHERE attrelid = TG_RELID
          AND attname = 'scope_tag'
          AND NOT attisdropped
    ) INTO v_has_scope;

    IF NOT v_has_scope THEN
        PERFORM _bump_corpus_generations(ARRAY['public', '*global*']);
        RETURN NULL;
    END IF;

    SELECT
        COALESCE(bool_or(s IS NULL OR s = '' OR s = 'public'), FALSE),
        array_agg(DISTINCT s) FILTER (WHERE s IS NOT NULL AND s <> '')
    INTO v_needs_global, v_scopes
    FROM (
        SELECT btrim(to_jsonb(orw) ->> 'scope_tag') AS s
        FROM old_rows orw
    ) AS raw_scopes;

    IF v_needs_global THEN
        v_scopes := array_cat(COALESCE(v_scopes, ARRAY[]::TEXT[]), ARRAY['public', '*global*']);
    END IF;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_entity_aliases_upd()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_has_scope BOOLEAN;
    v_has_rows BOOLEAN;
    v_needs_global BOOLEAN := FALSE;
    v_scopes TEXT[];
BEGIN
    SELECT (EXISTS (SELECT 1 FROM old_rows) OR EXISTS (SELECT 1 FROM new_rows)) INTO v_has_rows;
    IF NOT v_has_rows THEN
        RETURN NULL;
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM pg_attribute
        WHERE attrelid = TG_RELID
          AND attname = 'scope_tag'
          AND NOT attisdropped
    ) INTO v_has_scope;

    IF NOT v_has_scope THEN
        PERFORM _bump_corpus_generations(ARRAY['public', '*global*']);
        RETURN NULL;
    END IF;

    SELECT
        COALESCE(bool_or(s IS NULL OR s = '' OR s = 'public'), FALSE),
        array_agg(DISTINCT s) FILTER (WHERE s IS NOT NULL AND s <> '')
    INTO v_needs_global, v_scopes
    FROM (
        SELECT btrim(to_jsonb(orw) ->> 'scope_tag') AS s FROM old_rows orw
        UNION ALL
        SELECT btrim(to_jsonb(nr) ->> 'scope_tag') AS s FROM new_rows nr
    ) AS raw_scopes;

    IF v_needs_global THEN
        v_scopes := array_cat(COALESCE(v_scopes, ARRAY[]::TEXT[]), ARRAY['public', '*global*']);
    END IF;

    PERFORM _bump_corpus_generations(v_scopes);
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_cg_entity_aliases_ins ON entity_aliases;
CREATE TRIGGER trg_cg_entity_aliases_ins
    AFTER INSERT ON entity_aliases
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_entity_aliases_ins();

DROP TRIGGER IF EXISTS trg_cg_entity_aliases_upd ON entity_aliases;
CREATE TRIGGER trg_cg_entity_aliases_upd
    AFTER UPDATE ON entity_aliases
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_entity_aliases_upd();

DROP TRIGGER IF EXISTS trg_cg_entity_aliases_del ON entity_aliases;
CREATE TRIGGER trg_cg_entity_aliases_del
    AFTER DELETE ON entity_aliases
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_entity_aliases_del();

DROP TRIGGER IF EXISTS trg_cg_entity_aliases_trunc ON entity_aliases;
CREATE TRIGGER trg_cg_entity_aliases_trunc
    AFTER TRUNCATE ON entity_aliases
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_trunc();

-- ---------------------------------------------------------------------------
-- 5. material_grades (global invalidation via '*global*')
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION _trg_fn_cg_global_ins()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM new_rows) THEN
        PERFORM _bump_corpus_generations(ARRAY['*global*']);
    END IF;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_global_del()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM old_rows) THEN
        PERFORM _bump_corpus_generations(ARRAY['*global*']);
    END IF;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION _trg_fn_cg_global_upd()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM old_rows) OR EXISTS (SELECT 1 FROM new_rows) THEN
        PERFORM _bump_corpus_generations(ARRAY['*global*']);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_cg_material_grades_ins ON material_grades;
CREATE TRIGGER trg_cg_material_grades_ins
    AFTER INSERT ON material_grades
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_ins();

DROP TRIGGER IF EXISTS trg_cg_material_grades_upd ON material_grades;
CREATE TRIGGER trg_cg_material_grades_upd
    AFTER UPDATE ON material_grades
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_upd();

DROP TRIGGER IF EXISTS trg_cg_material_grades_del ON material_grades;
CREATE TRIGGER trg_cg_material_grades_del
    AFTER DELETE ON material_grades
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_del();

DROP TRIGGER IF EXISTS trg_cg_material_grades_trunc ON material_grades;
CREATE TRIGGER trg_cg_material_grades_trunc
    AFTER TRUNCATE ON material_grades
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_trunc();

-- ---------------------------------------------------------------------------
-- 6. entity_relations (global invalidation via '*global*')
-- ---------------------------------------------------------------------------

DROP TRIGGER IF EXISTS trg_cg_entity_relations_ins ON entity_relations;
CREATE TRIGGER trg_cg_entity_relations_ins
    AFTER INSERT ON entity_relations
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_ins();

DROP TRIGGER IF EXISTS trg_cg_entity_relations_upd ON entity_relations;
CREATE TRIGGER trg_cg_entity_relations_upd
    AFTER UPDATE ON entity_relations
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_upd();

DROP TRIGGER IF EXISTS trg_cg_entity_relations_del ON entity_relations;
CREATE TRIGGER trg_cg_entity_relations_del
    AFTER DELETE ON entity_relations
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_del();

DROP TRIGGER IF EXISTS trg_cg_entity_relations_trunc ON entity_relations;
CREATE TRIGGER trg_cg_entity_relations_trunc
    AFTER TRUNCATE ON entity_relations
    FOR EACH STATEMENT
    EXECUTE FUNCTION _trg_fn_cg_global_trunc();
