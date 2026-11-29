# Recipe: NBO 3.1 / NBO 7.0 Analysis, .nbo Extraction, and Standalone GenNBO

Use CompUtils to run NBO with Gaussian (`-nbo`), auto-extract `.nbo` and patch `.47` archives, query large NBO
outputs via mmap without reading 50 MB text files, and run standalone GenNBO on SLURM (`cu -gennbo`).

## 1. Running NBO in Gaussian (`-sp -nbo` / `-opt -nbo`)

`-nbo` adds `pop=nbo7read` (or `pop=nboread` when `nboVersion = 3`), merges any `nboPopOptions` (e.g.
`savenbos,savenlmos`), and appends `$NBO <keywords> FILE=<name> ARCHIVE $END` cleanly without duplicate `FILE=` or
`ARCHIVE` tokens:

    {cu} -sp 8a.out -nbo --dry-run --json

When `autoExtractNbo = true` (default), the Gaussian job script automatically slices `<name>.nbo` and patches line 2
of `<name>.47` (stripping `ARCHIVE` so future `gennbo` runs do not clobber `.47`) on the compute node right after
Gaussian finishes.

## 2. Inspecting NBO Metadata and Querying Properties (`-info` & `-scrape --nbo`)

Read compact NBO metadata (`nboVersion`, `nboKeywords`, sibling `.nbo`/`.47`/`.31`..`.46` files, `sections`, and any
transition-metal NBO 3.1 warning) from either a Gaussian `.out` or a standalone `.nbo` file:

    {cu} -info 7aSin_SP.out --json

Query large tables directly via mmap (`npa`, `e2`, `steric`, `wiberg`, `nlmo`, `summary`) with atom/pair/threshold
filters (`--atoms`, `--donor`, `--acceptor`, `--pair`, `--min`, `--nbo-spin`, `--top`):

    {cu} -scrape 7aSin_SP.out --nbo npa --atoms '1,47-50' --json
    {cu} -scrape 7aSin_SP.out --nbo e2 --donor 1 --min 5.0 --top 20 --json
    {cu} -scrape 7aSin_SP.out --nbo steric --pair 1-67 --min 1.0 --json
    {cu} -scrape MeS_TS.nbo --nbo wiberg --pair 2-3 --json

## 3. Extracting `.nbo` Manually and Running Standalone GenNBO on SLURM (`-gennbo`)

Slice an existing Gaussian `-nbo` `.out` into `<name>.nbo` and patch `<name>.47` without recomputing DFT or GenNBO:

    {cu} -gennbo 7aSin_SP.out --extract --json

Re-run NBO 7.0 with new keywords on an existing `.47` archive as a tracked SLURM job (never run `gennbo` on a login
node; bare keywords are auto-wrapped and safe inside `ssh ... "..."` without shell dollar expansion):

    {cu} -gennbo 7aSin.47 --keywords 'STERIC BNDIDX NLMO PLOT' --dry-run --json
