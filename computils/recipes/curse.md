# Recipe: Reaction Sequence Engine (`cu -curse`) and DAG NTS

Use `cu -curse` to run full conformational and DFT reaction pipelines across a lightweight Directed Acyclic Graph
(DAG) in the Neva-Touch Scheduler: CREST 1->N fan-out, Opt/ModRed/Stab/OptTS convergence + eigenvector gates,
login-node-safe conformer deduplication (`--dedupe`), and closed/open-shell Gaussian or ORCA Single Points.

## 1. Four Canonical Species Tracks

- **Intermediate (CSS):** `[CREST ->] Opt+Freq -> [Barrier] -> SP`
- **Intermediate (OSS / OPEN):** `[CREST ->] Opt+Freq -> [Barrier] -> Stab SP` (Gaussian `Stable=Opt`, or ORCA
  `%scf STABPerform true STABRestartUHFifUnstable true end`)
- **TS (CSS):** `[CREST ->] ModRed+Freq -> OptTS+Freq` (`--ts-hessian readfc|calcfc`) `-> [Barrier] -> SP`
- **TS (OSS / OPEN):** `[CREST ->] ModRed+Freq -> Stable=Opt -> OptTS+Freq` (always enforces `calcfc` after `Stab`)
  `-> [Barrier] -> Stab SP`

    {cu} -curse batch.cueif --top 10 --ewin 5.0 --int-method b3lyp --ts-method b3lyp-ts --sp-method m062x --dry-run --json

Mixed `.cueif` files can include `Skip CREST: true` on rigid intermediates/TSs alongside `Skip CREST: false` on
flexible species, or override with `--skip-crest`:

    {cu} -curse --smiles 'CCO' --name ethanol --skip-crest --dedupe --dry-run --json

## 2. Waiting on a Full DAG Tree and Finishing With GoodVibes

Track an entire `CREST -> N Opts -> M SPs` DAG tree without intermediate wakeups using `--wait-mode all`:

    {cu} -st --wait 24769828 --wait-mode all --json

CURSE deliberately stops after all unique Single Points terminate (writing `<base>.curse.json` and `<root>.cudf`) and
never invokes GoodVibes automatically, so the human or agent inspects warnings and `_re` conformer names before
running `{cu} -gv`.
