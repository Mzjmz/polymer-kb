"""Domain contracts for intervals, conditions, properties, standards, and identity."""

from polymer_kb.domain.conditions import (
    NULLABLE_CONDITION_FIELDS,
    TestCondition,
    cond_field_equal,
    conditions_equal,
    value_role_bucket,
)
from polymer_kb.domain.identity import (
    ParserSchemaContractError,
    assert_parser_schema_contract,
    assign_block_ids,
    compute_block_id,
    compute_parser_fingerprint,
    compute_schema_signature,
    extract_exact_tokens,
    normalize_block_text,
    quantize_bbox,
)
from polymer_kb.domain.intervals import (
    DEFAULT_REL_EPS,
    InvalidIntervalError,
    NormalizedInterval,
    ParsedValueExpression,
    compute_tol,
    interval_satisfies,
    intervals_intersect,
    parse_value_expression,
    strictly_left,
)
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    OutOfPhysicalBoundsError,
    PropertyNormalizationResult,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.domain.standards import NormalizedStandard, normalize_test_standard

__all__ = [
    "DEFAULT_REL_EPS",
    "NULLABLE_CONDITION_FIELDS",
    "PROPERTY_VOCABULARY",
    "InvalidIntervalError",
    "NormalizedInterval",
    "NormalizedStandard",
    "OutOfPhysicalBoundsError",
    "ParsedValueExpression",
    "ParserSchemaContractError",
    "PropertyNormalizationResult",
    "TestCondition",
    "UnsupportedUnitError",
    "assert_parser_schema_contract",
    "assign_block_ids",
    "compute_block_id",
    "compute_parser_fingerprint",
    "compute_schema_signature",
    "compute_tol",
    "cond_field_equal",
    "conditions_equal",
    "extract_exact_tokens",
    "interval_satisfies",
    "intervals_intersect",
    "normalize_block_text",
    "normalize_property_value",
    "normalize_test_standard",
    "parse_value_expression",
    "quantize_bbox",
    "strictly_left",
    "value_role_bucket",
]
