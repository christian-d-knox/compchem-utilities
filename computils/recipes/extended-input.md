# Recipe: Batch Optimization, Conformer Funnels, and Libraries via .cueif

Use CompUtils Extended Input Format (`.cueif`, UTF-8 without BOM, LF) to organize multi-molecule batches or CREST
conformer funnels for `-opt`, `-crest`, `-xyz`, and `-info`.

## 1. File Grammar

Each structure begins with a section header `=== Name ===`, followed by `Key: Value` fields and indented blocks:

- `Charge:` integer charge (required)
- `Multiplicity:` positive integer spin multiplicity (required)
- `Spin:` optional singlet spin override (`css`, `oss`, or `open`)
- `SMILES:` optional SMILES string (RDKit builds 3D coordinates when `Coordinates:` is omitted)
- `Structure Type:` optional `Intermediate` or `TS` (selects `--int-method` vs `--ts-method` in `-opt`)
- `Method:` optional Optimization or Conformer Search Method name overriding CLI defaults for that entry
- `Coordinates:` indented XYZ atom lines (`El X Y Z`), omitting atom count and comment line
- `Constraints:` indented lines (`B i j [val] [F]`, `A i j k`, `D i j k l`, `atoms ...`, `elements ...`, `fix ...`)

CREST energies are omitted from `.cueif` files (standalone GFN energies are not reliable for reaction profiles). When
conformer jobs named `BASE_confN` finish, `BASE_confN.cudf` automatically records `CREST Source`, `CREST Rel E`, and
`CREST Population` from the sibling `BASE.cudf`.

## 2. Exporting CREST or Multi-Frame XYZ Ensembles to .cueif

From a finished CREST output (`Charge`, `Multiplicity`, and echoed constraints are inherited automatically):

    {cu} -xyz 8a_CREST.out --top 10 --ewin 5.0 --write-eif 8a_confs.cueif --json

From a raw multi-frame `.xyz` (the human supplies `--charge` and `--mult`):

    {cu} -xyz crest_conformers.xyz --charge 0 --mult 1 --top 10 --ewin 5.0 --write-eif 8a_confs.cueif --json

## 3. Inspecting a .cueif File

Read entry counts, names, and any validation problems without submitting jobs:

    {cu} -info 8a_confs.cueif --json

## 4. Batch Optimization (`-opt`)

Filter and preview optimizations directly from a CREST ensemble (writes `8a_conformers.cueif` or `--write-eif PATH`,
then builds each `8a_confN` job with optional Neva-Touch Scheduler `--then-sp`):

    {cu} -opt 8a_CREST.out --top 10 --ewin 5.0 --method b3lyp --then-sp --dry-run --json

Submit a mixed `Intermediate` / `TS` `.cueif` batch (`Structure Type: TS` with `Constraints:` automatically builds a
2-stage `ModRed -> TS` Gaussian job with `nofreeze`; `Spin: css|oss` sets singlet spin per entry; SMILES-only entries
generate RDKit 3D conformers):

    {cu} -opt batch.cueif --int-method b3lyp --ts-method b3lyp-ts --then-sp --dry-run --json

Review `written[]`, methods, and constraints with the human before submitting. Each `--then-sp` optimization tracks its
own `NAME.chain.json` for Neva-Touch Scheduler follow-up.

## 5. Batch CREST Conformer Libraries (`-crest`)

Build and submit independent CREST searches across every XYZ or SMILES entry in a `.cueif` library (per-entry
`Constraints:` become each job's `.constraints` file, and per-entry `Method:` overrides `--method`):

    {cu} -crest library.cueif --method gfn2 --dry-run --json
