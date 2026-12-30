"""Wave 6 Track 4 offline tests for experiment DocType schema compatibility."""

from __future__ import annotations

from polymer_kb.api.schemas import DocTypeName


def test_doc_type_schema_includes_experiment_types() -> None:
    assert "LAB_EXPERIMENT" in DocTypeName.__args__
    assert "PROJECT_REPORT" in DocTypeName.__args__
