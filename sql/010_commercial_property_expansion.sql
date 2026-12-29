-- DO NOT run against frozen v1 (polymer_kb); additive commercial schema only.
-- Wave 20 Slice 2: Commercial property expansion (26 -> 33).
-- Note: material_properties.property_name_std is VARCHAR(64) with no DB CHECK/ENUM
-- or catalog table in sql/001..009, so the 7 new properties require no column change.
-- Only chk_mp_condition_direction (introduced by sql/009) needs relaxation to admit
-- IN_PLANE / THROUGH_PLANE for thermal_conductivity anisotropy.

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'material_properties'
          AND column_name = 'condition_direction'
    ) THEN
        ALTER TABLE material_properties
            DROP CONSTRAINT IF EXISTS chk_mp_condition_direction;

        ALTER TABLE material_properties
            ADD CONSTRAINT chk_mp_condition_direction
            CHECK (
                condition_direction IS NULL
                OR condition_direction IN ('MD', 'TD', 'ISO', 'IN_PLANE', 'THROUGH_PLANE')
            );
    END IF;
END $$;
