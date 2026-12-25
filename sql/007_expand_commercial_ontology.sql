-- Expand polymer_family CHECK constraints from 17 to 34 commercial polymer families (W12-01).
-- Idempotent and non-destructive: leaves sql/001..006 untouched.

ALTER TABLE raw_documents DROP CONSTRAINT IF EXISTS chk_rd_polymer_family;
ALTER TABLE raw_documents ADD CONSTRAINT chk_rd_polymer_family CHECK (
    polymer_family IN (
        'PA66', 'PC', 'EPOXY', 'MULTI',
        'PA6', 'PLA', 'PEEK', 'TPU', 'PU', 'PSU', 'PBAT',
        'PET', 'PE', 'PP', 'PI', 'PDMS', 'PVDF',
        'PPA', 'PPS', 'LCP', 'PEI', 'ABS', 'POM', 'PBT',
        'PA12', 'PA11', 'PA46', 'PA612', 'PA9T', 'PA10T',
        'PES', 'PPSU', 'PMMA', 'PTFE'
    )
);

ALTER TABLE material_grades DROP CONSTRAINT IF EXISTS chk_mg_polymer_family;
ALTER TABLE material_grades ADD CONSTRAINT chk_mg_polymer_family CHECK (
    polymer_family IN (
        'PA66', 'PC', 'EPOXY', 'MULTI',
        'PA6', 'PLA', 'PEEK', 'TPU', 'PU', 'PSU', 'PBAT',
        'PET', 'PE', 'PP', 'PI', 'PDMS', 'PVDF',
        'PPA', 'PPS', 'LCP', 'PEI', 'ABS', 'POM', 'PBT',
        'PA12', 'PA11', 'PA46', 'PA612', 'PA9T', 'PA10T',
        'PES', 'PPSU', 'PMMA', 'PTFE'
    )
);

ALTER TABLE research_projects DROP CONSTRAINT IF EXISTS chk_rp_polymer_family;
ALTER TABLE research_projects ADD CONSTRAINT chk_rp_polymer_family CHECK (
    polymer_family IN (
        'PA66', 'PC', 'EPOXY', 'MULTI',
        'PA6', 'PLA', 'PEEK', 'TPU', 'PU', 'PSU', 'PBAT',
        'PET', 'PE', 'PP', 'PI', 'PDMS', 'PVDF',
        'PPA', 'PPS', 'LCP', 'PEI', 'ABS', 'POM', 'PBT',
        'PA12', 'PA11', 'PA46', 'PA612', 'PA9T', 'PA10T',
        'PES', 'PPSU', 'PMMA', 'PTFE'
    )
);
