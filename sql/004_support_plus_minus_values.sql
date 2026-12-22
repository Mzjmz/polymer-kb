-- Wave 7B: Enable closed mean ± sd intervals ('plus_minus') for academic papers.
-- Idempotent and non-destructive. Keeps 'plus_minus_unsupported' and
-- 'bounded_open_unsupported' blocked by chk_mp_state_trust_matrix and leaves
-- v_searchable_properties unchanged.

ALTER TABLE material_properties DROP CONSTRAINT IF EXISTS chk_mp_value_relation;
ALTER TABLE material_properties ADD CONSTRAINT chk_mp_value_relation CHECK (
    value_relation IN (
        'exact', 'range_closed', 'gt', 'gte', 'lt', 'lte', 'approx', 'enum',
        'plus_minus', 'plus_minus_unsupported', 'bounded_open_unsupported'
    )
);

ALTER TABLE material_properties DROP CONSTRAINT IF EXISTS chk_mp_searchable_value_valid;
ALTER TABLE material_properties ADD CONSTRAINT chk_mp_searchable_value_valid CHECK (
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
        value_relation = 'plus_minus'
        AND si_lower IS NOT NULL
        AND si_upper IS NOT NULL
        AND si_lower <= si_upper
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
);
