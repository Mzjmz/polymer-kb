ALTER TABLE raw_documents DROP CONSTRAINT IF EXISTS chk_rd_polymer_family;
ALTER TABLE raw_documents ADD CONSTRAINT chk_rd_polymer_family CHECK (
    polymer_family IN (
        'PA66', 'PC', 'EPOXY', 'MULTI',
        'PA6', 'PLA', 'PEEK', 'TPU', 'PU', 'PSU', 'PBAT',
        'PET', 'PE', 'PP', 'PI', 'PDMS', 'PVDF'
    )
);
ALTER TABLE material_grades DROP CONSTRAINT IF EXISTS chk_mg_polymer_family;
ALTER TABLE material_grades ADD CONSTRAINT chk_mg_polymer_family CHECK (
    polymer_family IN (
        'PA66', 'PC', 'EPOXY', 'MULTI',
        'PA6', 'PLA', 'PEEK', 'TPU', 'PU', 'PSU', 'PBAT',
        'PET', 'PE', 'PP', 'PI', 'PDMS', 'PVDF'
    )
);
