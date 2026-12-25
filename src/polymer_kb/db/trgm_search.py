"""Scoped PostgreSQL ``pg_trgm`` fuzzy grade lookup with Python fallback.

Matches ``material_grades.canonical_grade`` and approved
``entity_aliases.alias_text`` while strictly enforcing ``scope_tag`` tenant
isolation via accessible ``raw_documents`` links in ``material_properties``
(and ``experiment_runs`` when present).
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from typing import Any

_HAS_PG_TRGM_SQL = """
SELECT EXISTS (
    SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'
)
"""

_HAS_EXPERIMENT_RUNS_SQL = "SELECT to_regclass('experiment_runs') IS NOT NULL"

_HAS_EA_SCOPE_COL_SQL = """
SELECT EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = current_schema()
      AND table_name = 'entity_aliases'
      AND column_name = 'scope_tag'
) AS has_col
"""


def _scope_exists_clause(has_experiment_runs: bool) -> str:
    mp_exists = (
        "EXISTS ("
        "SELECT 1 FROM material_properties mp "
        "JOIN raw_documents rd ON rd.doc_id = mp.doc_id "
        "WHERE mp.grade_id = mg.grade_id AND rd.scope_tag = %(scope_tag)s"
        ")"
    )
    if not has_experiment_runs:
        return mp_exists
    er_exists = (
        "EXISTS ("
        "SELECT 1 FROM experiment_runs er "
        "JOIN raw_documents rd ON rd.doc_id = er.doc_id "
        "WHERE er.grade_id = mg.grade_id AND rd.scope_tag = %(scope_tag)s"
        ")"
    )
    return f"({mp_exists} OR {er_exists})"


def _trgm_similarity_py(left: str, right: str) -> float:
    """PostgreSQL-style trigram similarity fallback (used if pg_trgm is absent)."""

    a = _trigrams(left)
    b = _trigrams(right)
    if not a and not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _trigrams(text: str) -> set[str]:
    normalized = " ".join(text.casefold().split())
    if not normalized:
        return set()
    padded = f"  {normalized} "
    return {padded[i : i + 3] for i in range(max(0, len(padded) - 2))}


def _build_filter_clauses(
    *,
    scope_tag: str,
    polymer_family: str | None,
    manufacturer: str | None,
    has_experiment_runs: bool,
) -> tuple[str, dict[str, Any]]:
    clauses = [_scope_exists_clause(has_experiment_runs)]
    params: dict[str, Any] = {"scope_tag": scope_tag}
    if polymer_family is not None:
        clauses.append("UPPER(mg.polymer_family) = UPPER(%(polymer_family)s)")
        params["polymer_family"] = polymer_family
    if manufacturer is not None:
        clauses.append("LOWER(mg.manufacturer) = LOWER(%(manufacturer)s)")
        params["manufacturer"] = manufacturer
    return " AND ".join(clauses), params


def _has_extension_pg_trgm(conn: Any) -> bool:
    row = conn.execute(_HAS_PG_TRGM_SQL).fetchone()
    return bool(row and row[0])


def _has_table_experiment_runs(conn: Any) -> bool:
    """Safely detect ``experiment_runs`` without leaving IDLE connections open."""

    if not callable(getattr(conn, "execute", None)):
        return False
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    status_name = (
        str(getattr(tx_status, "name", tx_status)).upper()
        if tx_status is not None
        else ""
    )
    was_idle = status_name == "IDLE"
    use_sp = status_name == "INTRANS"
    sp_name = "_polymer_kb_trgm_has_er_sp"
    try:
        if use_sp:
            conn.execute(f"SAVEPOINT {sp_name}")
        cur = conn.execute(_HAS_EXPERIMENT_RUNS_SQL)
        row = cur.fetchone() if cur is not None and callable(getattr(cur, "fetchone", None)) else None
        raw: Any = None
        if isinstance(row, Mapping):
            raw = next(iter(row.values()), None)
        elif isinstance(row, (tuple, list)) and row:
            raw = row[0]
        exists = bool(raw)
        if use_sp:
            with suppress(Exception):
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return exists
    except Exception:  # noqa: BLE001 - safe fallback when metadata probe fails
        if use_sp:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return False


def _has_entity_alias_scope_column(conn: Any) -> bool:
    """Safely detect ``entity_aliases.scope_tag`` without leaving IDLE connections open."""

    if not callable(getattr(conn, "execute", None)):
        return False
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    status_name = (
        str(getattr(tx_status, "name", tx_status)).upper()
        if tx_status is not None
        else ""
    )
    was_idle = status_name == "IDLE"
    use_sp = status_name == "INTRANS"
    sp_name = "_polymer_kb_trgm_ea_scope_sp"
    try:
        if use_sp:
            conn.execute(f"SAVEPOINT {sp_name}")
        cur = conn.execute(_HAS_EA_SCOPE_COL_SQL)
        row = cur.fetchone() if cur is not None and callable(getattr(cur, "fetchone", None)) else None
        raw: Any = None
        if isinstance(row, Mapping):
            if "has_col" in row:
                raw = row["has_col"]
            elif "exists" in row:
                raw = row["exists"]
        elif isinstance(row, (tuple, list)) and row:
            raw = row[0]
        exists = raw if isinstance(raw, bool) else False
        if use_sp:
            with suppress(Exception):
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return exists
    except Exception:  # noqa: BLE001 - safe fallback to pre-009 compatibility
        if use_sp:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return False


def fuzzy_search_grades_trgm(
    conn: Any,
    query: str,
    *,
    scope_tag: str = "public",
    polymer_family: str | None = None,
    manufacturer: str | None = None,
    limit: int = 10,
    min_similarity: float = 0.25,
) -> list[dict[str, Any]]:
    """Fuzzy-search polymer grades by canonical name or approved alias.

    Strictly scoped to ``scope_tag`` so public callers never see grades that
    only appear in ``project:*`` documents. Falls back to Python trigram
    similarity if the ``pg_trgm`` extension is not installed on ``conn``.
    """

    if not isinstance(query, str):
        raise TypeError("query must be a string")
    if not isinstance(scope_tag, str) or not scope_tag:
        raise ValueError("scope_tag must be a non-empty string")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive int")
    if (
        isinstance(min_similarity, bool)
        or not isinstance(min_similarity, (int, float))
        or not (0.0 <= float(min_similarity) <= 1.0)
    ):
        raise ValueError("min_similarity must be between 0.0 and 1.0")

    cleaned_query = " ".join(query.split())
    if not cleaned_query:
        return []

    has_experiment_runs = _has_table_experiment_runs(conn)
    has_alias_scope = _has_entity_alias_scope_column(conn)
    where_sql, params = _build_filter_clauses(
        scope_tag=scope_tag,
        polymer_family=polymer_family,
        manufacturer=manufacturer,
        has_experiment_runs=has_experiment_runs,
    )
    params["query"] = cleaned_query
    params["min_similarity"] = float(min_similarity)
    params["limit"] = limit

    if _has_extension_pg_trgm(conn):
        return _search_with_pg_trgm(
            conn, where_sql, params, has_alias_scope=has_alias_scope
        )
    return _search_with_python_fallback(
        conn, where_sql, params, has_alias_scope=has_alias_scope
    )


def _search_with_pg_trgm(
    conn: Any,
    where_sql: str,
    params: dict[str, Any],
    *,
    has_alias_scope: bool = False,
) -> list[dict[str, Any]]:
    alias_scope_sql = " AND ea.scope_tag = %(scope_tag)s" if has_alias_scope else ""
    sql = f"""
    WITH scoped_grades AS (
        SELECT
            mg.grade_id,
            mg.canonical_grade,
            mg.polymer_family,
            mg.manufacturer
        FROM material_grades mg
        WHERE {where_sql}
    ),
    candidates AS (
        SELECT
            sg.grade_id,
            sg.canonical_grade,
            sg.polymer_family,
            sg.manufacturer,
            sg.canonical_grade AS matched_text,
            'canonical_grade' AS match_source,
            similarity(sg.canonical_grade, %(query)s) AS sim
        FROM scoped_grades sg
        WHERE similarity(sg.canonical_grade, %(query)s) >= %(min_similarity)s

        UNION ALL

        SELECT
            sg.grade_id,
            sg.canonical_grade,
            sg.polymer_family,
            sg.manufacturer,
            ea.alias_text AS matched_text,
            'alias' AS match_source,
            similarity(ea.alias_text, %(query)s) AS sim
        FROM scoped_grades sg
        JOIN entity_aliases ea ON ea.grade_id = sg.grade_id{alias_scope_sql}
        WHERE ea.approved = TRUE
          AND similarity(ea.alias_text, %(query)s) >= %(min_similarity)s
    ),
    ranked AS (
        SELECT
            grade_id,
            canonical_grade,
            polymer_family,
            manufacturer,
            matched_text,
            match_source,
            sim,
            ROW_NUMBER() OVER (
                PARTITION BY grade_id
                ORDER BY sim DESC,
                         CASE match_source WHEN 'canonical_grade' THEN 0 ELSE 1 END,
                         matched_text ASC
            ) AS rn
        FROM candidates
    )
    SELECT
        grade_id,
        canonical_grade,
        polymer_family,
        manufacturer,
        matched_text,
        match_source,
        sim
    FROM ranked
    WHERE rn = 1
    ORDER BY sim DESC, canonical_grade ASC, grade_id ASC
    LIMIT %(limit)s
    """
    rows = conn.execute(sql, params).fetchall()
    return [
        {
            "grade_id": str(row[0]),
            "canonical_grade": str(row[1]),
            "polymer_family": str(row[2]),
            "manufacturer": str(row[3]) if row[3] is not None else None,
            "matched_text": str(row[4]),
            "match_source": str(row[5]),
            "similarity": float(row[6]),
        }
        for row in rows
    ]


def _search_with_python_fallback(
    conn: Any,
    where_sql: str,
    params: dict[str, Any],
    *,
    has_alias_scope: bool = False,
) -> list[dict[str, Any]]:
    query = str(params["query"])
    min_sim = float(params["min_similarity"])
    limit = int(params["limit"])
    alias_scope_sql = " AND ea.scope_tag = %(scope_tag)s" if has_alias_scope else ""
    sql = f"""
    SELECT
        mg.grade_id,
        mg.canonical_grade,
        mg.polymer_family,
        mg.manufacturer,
        ea.alias_text
    FROM material_grades mg
    LEFT JOIN entity_aliases ea
        ON ea.grade_id = mg.grade_id AND ea.approved = TRUE{alias_scope_sql}
    WHERE {where_sql}
    """
    rows = conn.execute(sql, params).fetchall()
    best_by_grade: dict[str, dict[str, Any]] = {}
    for row in rows:
        grade_id = str(row[0])
        canonical = str(row[1])
        polymer_family = str(row[2])
        manufacturer = str(row[3]) if row[3] is not None else None
        alias_text = str(row[4]) if row[4] is not None else None

        checks: list[tuple[str, str, int]] = [(canonical, "canonical_grade", 0)]
        if alias_text:
            checks.append((alias_text, "alias", 1))
        for matched_text, match_source, priority in checks:
            sim = _trgm_similarity_py(matched_text, query)
            if sim < min_sim:
                continue
            prev = best_by_grade.get(grade_id)
            candidate_key = (-sim, priority, matched_text)
            if prev is None or candidate_key < prev["_sort_key"]:
                best_by_grade[grade_id] = {
                    "grade_id": grade_id,
                    "canonical_grade": canonical,
                    "polymer_family": polymer_family,
                    "manufacturer": manufacturer,
                    "matched_text": matched_text,
                    "match_source": match_source,
                    "similarity": float(sim),
                    "_sort_key": candidate_key,
                }
    ordered = sorted(
        best_by_grade.values(),
        key=lambda item: (-item["similarity"], item["canonical_grade"], item["grade_id"]),
    )
    results: list[dict[str, Any]] = []
    for item in ordered[:limit]:
        item.pop("_sort_key", None)
        results.append(item)
    return results


__all__ = ["fuzzy_search_grades_trgm"]
