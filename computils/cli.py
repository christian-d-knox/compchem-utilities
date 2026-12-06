import argparse, glob, sys
from pathlib import Path

from .defaults  import Defaults
from .prompts import AskBool, AskStr
from .intent import Intent, IntentDraft
from .actions import CubeOption, Action, FILE_ACTIONS
from .fileops import SCRAPE_MAX_LINES, SCRAPE_MAX_MATCHES
from . import agent

# Each action flag's argparse dest, and the Action it sets (the parser allows only one per invocation)
ACTION_FLAGS = {
    "run": Action.RUN, "singlePoint": Action.SINGLE_POINT, "bench": Action.BENCHMARK, "cube": Action.CUBE,
    "rerun": Action.RERUN, "formcheck": Action.FORM_CHECK, "excel": Action.EXCEL, "goodvibes": Action.GOODVIBES,
    "first": Action.FIRST_TIME_SETUP, "update": Action.UPDATE, "update_plugin": Action.UPDATE_PLUGIN,
    "environment": Action.ENVIRONMENT,
    "init": Action.INIT_PROJECT,
    "profile": Action.PROFILE, "refresh": Action.REFRESH, "attributions": Action.ATTRIBUTIONS,
    "neva_touch": Action.NEVA_TOUCH, "info": Action.INFO, "methods": Action.METHODS, "optimize": Action.OPTIMIZE,
    "si": Action.SI_SCRAPER, "agent": Action.AGENT, "xyz": Action.XYZ, "crest": Action.CREST,
    "cancel": Action.CANCEL, "scrape": Action.SCRAPE, "config": Action.CONFIG, "gennbo": Action.GENNBO,
    "curse": Action.CURSE, "tidy": Action.TIDY,
}


class _Parser(argparse.ArgumentParser):
    """argparse, but a usage error is raised (agent.UsageError), so Main can put it in the report (exit 2 either way)."""
    def error(self, message: str):
        self.print_usage(sys.stderr)
        raise agent.UsageError(message)


# Defines all the terminal flags the program can accept
def BuildParser() -> argparse.ArgumentParser:
    """The same argparse setup as commandLineParser, factored out for reuse."""
    parser = _Parser(prog="cu", description="CompUtils CLI")

    # Action flags (mutually exclusive — one action per invocation)
    actionGroup = parser.add_mutually_exclusive_group()
    actionGroup.add_argument('-r', '--run', nargs='+', metavar="FILE", help="Submit jobs as-written.")
    actionGroup.add_argument('-sp', '--singlePoint', nargs='+', metavar="FILE", help="Generate + submit single-point calculations.")
    actionGroup.add_argument('-b', '--bench', nargs='+', metavar="FILE", help="Generate + submit a benchmark suite.")
    actionGroup.add_argument('-cu', '--cube', nargs='+', metavar="FILE", help="Generate cube files via cubegen.")
    actionGroup.add_argument('-re', '--rerun', nargs='+', metavar="FILE", help="Regenerate a failed job and re-submit.")
    actionGroup.add_argument('-form', '--formcheck', nargs='+', metavar="FILE", help="Run formchk on Gaussian checkpoint files.")
    actionGroup.add_argument('-ex', '--excel', type=str, metavar="FILE", help="Convert GoodVibes output to xlsx.")
    actionGroup.add_argument('-gv', '--goodvibes', nargs='*', metavar="FILE",
                             help="Run GoodVibes interactively on the given outputs (default: every output here), then convert to xlsx.")
    actionGroup.add_argument('-first','--first', action='store_true', help="Re-run first-time setup.")
    actionGroup.add_argument('-up', '--update', action='store_true', help="Update CompUtils from GitHub.")
    actionGroup.add_argument('--update-plugin', action='store_true',
                             help="Update your lab's agent plugin on this computer (its git clone, with your "
                                  "GitHub sign-in): run on your own computer, not the cluster.")
    actionGroup.add_argument('-env', '--environment', nargs='*', metavar="ARG",
                             help="Show the CompUtils environments' status. 'refresh|rebuild|install [ENVIRONMENT]' "
                                  "updates one in the background (default: the one CompUtils runs from), e.g. "
                                  "'-env install debug'.")
    actionGroup.add_argument('-init', '--init', action='store_true', help="Mark the CWD as a project root.")
    actionGroup.add_argument('-profile', '--profile', nargs='?', const="", metavar="FILE",
                             help="Apply a lab profile (its clusters and shared settings). Without FILE, re-apply the last one.")
    actionGroup.add_argument('-refresh', '--refresh', nargs='?', const="", metavar="project",
                             help="Rewrite the config files in the current layout, keeping your values (old defaults and "
                                  "invalid values become the current default). With 'project', also the nearest project.toml.")
    actionGroup.add_argument('-attributions', '--attributions', action='store_true',
                             help="Show the license, disclaimer and credits: every program, library, method and service CompUtils relies on, with licenses and citations.")
    actionGroup.add_argument('-opt', '--optimize', nargs='*', metavar="FILE",
                             help="Write and submit an optimization of one molecule (an .xyz, a prior input or "
                                  "output, or --smiles in place of FILE), or a .cueif / filtered CREST conformer batch "
                                  "(--top/--ewin). See 'optimization' below.")
    actionGroup.add_argument('-crest', '--crest', nargs='*', metavar="FILE",
                             help="Write and submit a CREST conformer search of each molecule (an .xyz, a prior input "
                                  "or output, a .cueif batch, or --smiles in place of FILE), as the TUI's Conformer "
                                  "Search builder does. See 'conformer search' below.")
    actionGroup.add_argument('-si', '--si', action='store_true',
                             help="Write SI_coordinates.txt from this folder's outputs, as the TUI's SI Scraper does. "
                                  "See 'si scraper' below.")
    actionGroup.add_argument('-agent', '--agent', nargs='?', const="", metavar="TOPIC",
                             help="Print the skill that teaches an AI agent to drive CompUtils over ssh (SKILL.md), or "
                                  "one of its topics. See 'for agents and scripts' below.")
    actionGroup.add_argument('-info', '--info', nargs='+', metavar="FILE",
                             help="Show what each file says (status, charge, method, energy, thermal corrections, "
                                  "frequencies, convergence...), read once each. Read-only.")
    actionGroup.add_argument('-xyz', '--xyz', nargs='*', metavar="FILE",
                             help="Write each file's last geometry (an output's, or an input's own) as NAME.xyz, Gaussian "
                                  "or ORCA; or, with --smiles and --name, a SMILES' RDKit conformer.")
    actionGroup.add_argument('-cancel', '--cancel', nargs='+', metavar="JOB",
                             help="Cancel tracked jobs (IDs, names, or CLUSTER:ID), after asking. The tracker records "
                                  "it at once, and the Neva-Touch Scheduler takes no step after a cancelled job.")
    actionGroup.add_argument('-scrape', '--scrape', nargs='+', metavar="FILE",
                             help="Find lines in files by a regular expression (--find), read once each and bounded: "
                                  "for a value -info doesn't report. See 'scrape' below.")
    actionGroup.add_argument('-methods', '--methods', action='store_true',
                             help="List the Optimization and Single Point Methods in force here (project, else "
                                  "global).")
    actionGroup.add_argument('-config', '--config', action='store_true',
                             help="Inspect or edit ONLY the nearest project's .computils/ config (project.toml, "
                                  "keylists.cusf, spinstates.txt), never global config.")
    actionGroup.add_argument('-gennbo', '--gennbo', nargs='+', metavar="FILE",
                             help="Run standalone GenNBO on .47 archives via SLURM, or --extract .nbo and patch .47 "
                                  "from Gaussian -nbo outputs.")
    actionGroup.add_argument('-curse', '--curse', nargs='*', metavar="FILE",
                             help="Run CompUtils Reaction Sequence Engine (CURSE): SMILES/.xyz/.cueif/CREST.out "
                                  "through CREST -> Opt/ModRed/Stab/OptTS -> Dedupe -> Gaussian/ORCA SP.")
    actionGroup.add_argument('-tidy', '--tidy', nargs='*', metavar="FILE",
                             help="Promote winning _re# outputs to canonical stems (<name>.out, <name>_SP.out), "
                                  "archive superseded attempts into fails/ as <stem>_fail#.*, and record Failures "
                                  "counts in <root>.cudf.")
    # Handled in Main() before parsing; listed here for --help and so argparse rejects it alongside another action
    actionGroup.add_argument('-tui', '--tui', action='store_true', help="Open the TUI. Cannot be combined with any other flag.")
    # The Neva-Touch Scheduler's hook (nevatouch.HookCommand writes it into job scripts): never typed, so not listed
    actionGroup.add_argument('--neva-touch', nargs=3, metavar=("STEP", "FILE", "JOBID"), help=argparse.SUPPRESS)

    # Modifiers (apply to whichever action was chosen, where relevant)
    parser.add_argument('-st', '--stalk', action='store_true',
                        help="Stalk the submitted jobs. On its own, stalk every tracked job (any directory).")
    parser.add_argument('--dismiss', nargs='+', metavar="JOB",
                        help="With -st: stop tracking these jobs (IDs or names; 'ended': every ended one).")
    parser.add_argument('--wait', nargs='*', metavar="JOB",
                        help="With -st: wait until the waited jobs (IDs or names; none: every running one) reach "
                             "the --wait-mode endpoint (default: 'chain'), then report and exit. For agents: run it as "
                             "a background command instead of polling.")
    parser.add_argument('--wait-mode', type=str.lower, default=None, metavar="any|chain|all",
                        help="With --wait: when to wake up — 'chain' (default: when any job's full Neva-Touch "
                             "Scheduler chain finishes), 'any' (as soon as any individual job ends), or 'all' (only "
                             "once every waited job/chain has finished).")
    parser.add_argument('-ch', '--checkpoint', action='store_true', help="Enable Gaussian checkpoint files.")
    parser.add_argument('-nbo', '--nbo7', action='store_true', help="Enable NBO7 keylist.")
    parser.add_argument('-ovr', '--override', type=int, default=0, help="Index override for benchmark methods (zero-indexed).")
    # A job's own SLURM settings (the builders' rows), for any job command; where the cluster's header has the line
    parser.add_argument('--wall-time', default=None, metavar="HOURS",
                        help="With a job command: the jobs' wall time in whole hours (default: the config's wallTime).")
    parser.add_argument('--partition', default=None, metavar="NAME",
                        help="With a job command: the jobs' partition (default: the config's).")
    parser.add_argument('--cluster', default=None, metavar="NAME",
                        help="With a job command: the jobs' cluster, SLURM's -M (default: the config's; only where the "
                             "submission header sends -M).")
    parser.add_argument('--slurm-mem', type=int, default=None, metavar="GB",
                        help="With a job command (including -r): explicit SLURM #SBATCH --mem override in GB.")
    parser.add_argument('--fail-dir', default=None, metavar="NAME",
                        help="With -tidy: archive folder name for _fail# attempts (default: fails).")
    # -opt's settings (the Optimization builder's rows). --cpus/--memory are also the resources of the job a
    # Neva-Touch Scheduler hook generates (written into the hook)
    optGroup = parser.add_argument_group("optimization (-opt)")
    optGroup.add_argument('--method', metavar="NAME",
                          help="An Optimization Method by name (cu -methods lists them), or \"From Source\" for a prior "
                               "job's own route. Asked when not given. With -re: the re-run's corrected route.")
    optGroup.add_argument('--route', metavar="ROUTE",
                          help="A route of your own instead (as in Config › Job Keylists). With -sp: instead of "
                               "Single Point Methods' entry. With -re: a corrected route for the re-run (from the last "
                               "geometry, named as a re-run).")
    optGroup.add_argument('--charge', type=int, default=None, help="Default: the prior job's; asked for an .xyz.")
    optGroup.add_argument('--mult', type=int, default=None, metavar="MULTIPLICITY",
                          help="Default: the prior job's; asked for an .xyz.")
    optGroup.add_argument('--spin', type=str.lower, default=None, metavar="css|oss",
                          help="A singlet's spin (default: spinstates.txt, else the prior job's, else CSS).")
    optGroup.add_argument('--name', default=None,
                          help="The job's name (default: the file's). Needed with --smiles: also -xyz's file name.")
    optGroup.add_argument('--cpus', type=int, default=None,
                          help="CPUs of the inputs written (-opt, -sp, -b, -re; default: the config's).")
    optGroup.add_argument('--memory', type=float, default=None, metavar="GB",
                          help="Memory per core in GB (-opt, -sp, -b, -re; default: as the method needs).")
    optGroup.add_argument('--modred', action='append', default=[], metavar="STAGE=LINES",
                          help="A ModRedundant stage's lines: a file, or lines separated by ';' (e.g. 1='B 1 2 F').")
    optGroup.add_argument('--then-sp', action=argparse.BooleanOptionalAction, default=None,
                          help="The Neva-Touch Scheduler submits the single point when the optimization ends "
                               "(-opt: default qol.toml's autoNTS; -re: each re-run that optimizes, default off).")
    optGroup.add_argument('--sp-cpus', type=int, default=None, help="The single point's CPUs (default: the config's).")
    optGroup.add_argument('--sp-memory', type=float, default=None, metavar="GB",
                          help="The single point's memory per core in GB (default: as its method needs).")
    optGroup.add_argument('--sp-method', default=None, metavar="NAME",
                          help="The single point's method: a Single Point Methods entry by name (cu -methods; default: "
                               "the first).")
    optGroup.add_argument('--sp-route', default=None, metavar="ROUTE",
                          help="The single point's route of your own instead.")
    optGroup.add_argument('--sp-wall-time', default=None, metavar="HOURS",
                          help="The single point's wall time in whole hours (default: the config's).")
    optGroup.add_argument('--sp-partition', default=None, metavar="NAME",
                          help="The single point's partition (default: the optimization's).")
    optGroup.add_argument('--sp-cluster', default=None, metavar="NAME",
                          help="The single point's cluster, SLURM's -M (default: the optimization's).")
    optGroup.add_argument('--sp-nbo', action='store_true', help="The single point writes the NBO keylist (Gaussian).")
    optGroup.add_argument('--sp-checkpoint', action='store_true', help="The single point writes a checkpoint (Gaussian).")
    optGroup.add_argument('--no-gates', action='store_true',
                          help="Bypass Neva-Touch pre-SP quality gates (n_imag, inherited frozen coords, TS eigenvector).")
    # -crest's own settings (the Conformer Search builder's rows); --method/--route/--charge/--mult/--name/--cpus/--memory
    # are -opt's flags, read the same way
    crestGroup = parser.add_argument_group(
        "conformer search (-crest; also --method NAME: a Conformer Search Method, --route OPTIONS: CREST's options "
        "typed in full, --charge, --mult, --name SPECIES, --cpus, --memory)")
    crestGroup.add_argument('--constrain', default=None, metavar="LINES",
                            help="Constraints, ';' between lines (or a file): 'B i j' a bond, 'A i j k' an angle, "
                                 "'D i j k l' a dihedral (each held at the starting geometry's value unless one follows), "
                                 "'atoms 11-14', 'elements Pd', 'fix 2,4'. Atoms numbered from 1. With -re on a CREST "
                                 "output: replaces the ones it ran with.")
    crestGroup.add_argument('--force-constant', type=float, default=None, metavar="EH/BOHR2",
                            help="The constraints' force constant (default: 1.0).")
    # A SMILES instead of a file (smiles.py): -opt's molecule, or -xyz's geometry
    smilesGroup = parser.add_argument_group("from a SMILES (-opt, -xyz, -crest)")
    smilesGroup.add_argument('--smiles', default=None, metavar="SMILES",
                             help="Build the molecule from a SMILES with RDKit instead of reading a file (quote it): "
                                  "its charge and multiplicity come from the SMILES (formal charges; radicals + 1).")
    smilesGroup.add_argument('--rdkit-conformers', type=int, default=None, metavar="N",
                             help="How many RDKit conformers to build (default: qol.toml's rdkitConformers).")
    smilesGroup.add_argument('--rdkit-conformer', type=int, default=None, metavar="RANK",
                             help="Which RDKit conformer to use, by energy (default: 1, the lowest).")
    eifGroup = parser.add_argument_group("extended input & conformer batches (-opt, -crest, -xyz)")
    eifGroup.add_argument('--top', type=int, default=None, metavar="N",
                          help="Keep at most the first N conformers when reading a CREST output or multi-frame XYZ.")
    eifGroup.add_argument('--ewin', type=float, default=None, metavar="KCAL",
                          help="Keep only conformers within KCAL kcal/mol of the lowest conformer.")
    eifGroup.add_argument('--write-eif', default=None, metavar="PATH",
                          help="Write extracted conformer entries to a .cueif file (UTF-8 without BOM; with -xyz, "
                               "writes .cueif without submitting jobs).")
    eifGroup.add_argument('--int-method', default=None, metavar="NAME",
                          help="With -opt on a .cueif batch: Optimization Method for Intermediate entries (overridden "
                               "by an entry's own Method).")
    eifGroup.add_argument('--ts-method', default=None, metavar="NAME",
                          help="With -opt/-curse on a .cueif batch: Optimization Method for TS entries (overridden "
                               "by an entry's own Method).")
    curseGroup = parser.add_argument_group("reaction sequence engine (-curse)")
    curseGroup.add_argument('--skip-crest', action='store_true',
                            help="With -curse: skip CREST and submit RDKit/XYZ geometry directly to DFT.")
    curseGroup.add_argument('--dedupe', action=argparse.BooleanOptionalAction, default=None,
                            help="With -curse: toggle N-to-M conformer deduplication barrier (default: on).")
    curseGroup.add_argument('--crest-method', default=None, metavar="NAME",
                            help="With -curse: Conformer Search Method name (cu -methods; default: first).")
    curseGroup.add_argument('--ts-hessian', type=str.lower, choices=("readfc", "calcfc"), default=None,
                            help="With -curse: OptTS Hessian after ModRed+Freq for closed-shell TSs (open-shell TSs "
                                 "always enforce calcfc after Stab).")
    curseGroup.add_argument('--structure-type', type=str.lower, choices=("intermediate", "ts"), default=None,
                            help="With -curse on single files/--smiles: Intermediate or TS (default: Intermediate).")
    # -gv's settings (the GoodVibes Builder's rows): any of them, or a run nobody can answer, skips the wizard
    gvGroup = parser.add_argument_group("goodvibes (-gv; without these the wizard asks, unless nobody can answer)")
    gvGroup.add_argument('--qh', action=argparse.BooleanOptionalAction, default=None,
                         help="Head-Gordon's quasi-harmonic enthalpy (default: on).")
    gvGroup.add_argument('--cutoff', type=float, default=None, metavar="CM-1", help="The qh cutoff (default: 100).")
    gvGroup.add_argument('--entropy', type=str.lower, default=None, metavar="grimme|truhlar",
                         help="The quasi-harmonic entropy (default: grimme).")
    gvGroup.add_argument('--temperature', type=float, default=None, metavar="K", help="Default: 298.15.")
    gvGroup.add_argument('--concentration', type=float, default=None, metavar="MOL/L", help="Default: none (1 atm).")
    gvGroup.add_argument('--scale', default=None, metavar="FACTOR|auto",
                         help="The vibrational scale factor (default: 1.0; auto: GoodVibes picks one from the method).")
    gvGroup.add_argument('--spc', default=None, metavar="SUFFIX|none",
                         help="The single point files' suffix (default: detected, else the config's; none: no single "
                              "point corrections). -si takes a suffix only.")
    gvGroup.add_argument('--gv-allow', default=None, metavar="CATEGORIES",
                         help="Waive the consistency check's stops where differences are intended (e.g. a benchmark): "
                              "theory, solvation, dispersion, geometry, comma separated, or all (no check pass).")
    gvGroup.add_argument('--gv-keys', default=None, metavar="KEYS", help="More keys, passed to GoodVibes as written.")

    # -si's settings (the SI Scraper's rows)
    siGroup = parser.add_argument_group("si scraper (-si)")
    siGroup.add_argument('--opt-label', default=None, metavar="TEXT",
                         help="How the SI names the optimization method, e.g. '(U)B3LYP-D3/6-31G(d)'. Asked when not given.")
    siGroup.add_argument('--sp-label', default=None, metavar="TEXT", help="How it names the single point method. Asked too.")
    siGroup.add_argument('--phase', default=None, metavar="TEXT", help="Default: 'in solution'.")
    siGroup.add_argument('--free', type=str.lower, default=None, metavar="qh|g",
                         help="Free energies: qh (GoodVibes' qh-G, the default) or g.")
    siGroup.add_argument('--output', default=None, metavar="FILE", help="Default: SI_coordinates.txt.")
    siGroup.add_argument('--species', default=None, metavar="A,B,...",
                         help="The species to write, in order (default: list.txt's, else every one that can be).")

    # -scrape's search: what to find, which matches, and how much around each
    scrapeGroup = parser.add_argument_group("scrape (-scrape)")
    scrapeGroup.add_argument('--find', default=None, metavar="REGEX",
                             help="The regular expression (Python's regex syntax; case-insensitive unless --case). "
                                  "Its groups are reported as captured.")
    which = scrapeGroup.add_mutually_exclusive_group()
    which.add_argument('--latest', type=int, default=None, metavar="N", help="The last N matches (the default: 1).")
    which.add_argument('--earliest', type=int, default=None, metavar="N", help="The first N matches (stops there).")
    which.add_argument('--all', action='store_true', help=f"Every match (at most {SCRAPE_MAX_MATCHES}).")
    scrapeGroup.add_argument('--after', type=int, default=0, metavar="N", help="N lines after each match.")
    scrapeGroup.add_argument('--before', type=int, default=0, metavar="N", help="N lines before each match.")
    scrapeGroup.add_argument('--until', default=None, metavar="REGEX",
                             help=f"Each match's block: through the first later line matching REGEX (a table; at most "
                                  f"{SCRAPE_MAX_LINES} lines).")
    scrapeGroup.add_argument('--case', action='store_true', help="Match case exactly.")
    scrapeGroup.add_argument('--nbo', type=str.lower, default=None,
                             choices=("npa", "e2", "steric", "wiberg", "nlmo", "summary"),
                             help="Structured NBO property query on Gaussian -nbo outputs or standalone .nbo files "
                                  "(instead of --find/--until).")
    scrapeGroup.add_argument('--atoms', default=None, metavar="SPEC",
                             help="With -scrape --nbo: filter by 1-based atom index list/ranges (e.g. '1,47-50').")
    scrapeGroup.add_argument('--donor', default=None, metavar="SPEC",
                             help="With -scrape --nbo e2: filter by donor atom index list/ranges.")
    scrapeGroup.add_argument('--acceptor', default=None, metavar="SPEC",
                             help="With -scrape --nbo e2: filter by acceptor atom index list/ranges.")
    scrapeGroup.add_argument('--pair', default=None, metavar="A-B",
                             help="With -scrape --nbo steric|wiberg: filter interactions between atoms A and B.")
    scrapeGroup.add_argument('--min', type=float, default=None, dest="nbo_min", metavar="VALUE",
                             help="With -scrape --nbo: minimum E(2), |dE(i,j)| (kcal/mol), or Wiberg bond index.")
    scrapeGroup.add_argument('--nbo-spin', type=str.lower, default="all",
                             choices=("closed", "alpha", "beta", "all"),
                             help="With -scrape --nbo: spin block selector (default: all).")

    gennboGroup = parser.add_argument_group("standalone GenNBO & .nbo extraction (-gennbo)")
    gennboGroup.add_argument('--keywords', default=None, metavar="TEXT",
                             help="With -gennbo on .47 archives: $NBO keyword string (default: nboKeylist, ARCHIVE stripped).")
    gennboGroup.add_argument('--extract', action='store_true',
                             help="With -gennbo on Gaussian .out files: slice <name>.nbo and patch <name>.47 keywords.")

    # -config: project-level overrides in .computils/ only (never global)
    configGroup = parser.add_argument_group(
        "project config (-config; reads or edits only the nearest project's .computils/, never global)"
    )
    configGroup.add_argument('--set', action='append', default=[], metavar="KEY=VALUE",
                             help="Set a project-overridable key in project.toml (e.g. solvent=THF, CPU=32).")
    configGroup.add_argument('--unset', action='append', default=[], metavar="KEY",
                             help="Remove a project.toml override so it follows the global value.")
    configGroup.add_argument('--section', action='append', default=[], metavar="SECTION=CONTENT",
                             help="Replace a section in project keylists.cusf (file path or text).")
    configGroup.add_argument('--unset-section', action='append', default=[], metavar="SECTION",
                             help="Remove a section from project keylists.cusf so it follows the global section.")
    configGroup.add_argument('--add-entry', action='append', default=[], metavar="SECTION=ENTRY",
                             help="Add or update an entry in project keylists.cusf (e.g. opt=name:route, sp=route).")
    configGroup.add_argument('--remove-entry', action='append', default=[], metavar="SECTION=TARGET",
                             help="Remove an entry from project keylists.cusf by name (or 0-based index for sp).")
    configGroup.add_argument('--spin-state', action='append', default=[], metavar="PATTERN=STATE",
                             help="Add or update a singlet override in .computils/spinstates.txt (css or oss).")
    configGroup.add_argument('--unset-spin-state', action='append', default=[], metavar="PATTERN",
                             help="Remove a pattern from .computils/spinstates.txt.")

    # A Neva-Touch Scheduler re-run's count and the original stage it starts at (written into its hook; not listed)
    parser.add_argument('--reruns', type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument('--rerun-counts', default="", help=argparse.SUPPRESS)
    parser.add_argument('--first-stage', type=int, default=1, help=argparse.SUPPRESS)
    # A Neva-Touch Scheduler hook's chain file (nevatouch.ChainPath; written into the hook, not listed)
    parser.add_argument('--chain', default=None, help=argparse.SUPPRESS)
    # With --update-plugin: the plugin, as the daily reminder's command names it (default: the lab profile's)
    parser.add_argument('--plugin-dir', default=None, metavar="FOLDER",
                        help="With --update-plugin, the plugin's folder (default: the lab profile's "
                             "agentPluginFolder).")
    parser.add_argument('--plugin-updater', default=None, metavar="PATH",
                        help="With --update-plugin, its updater script, relative to its folder (default: the lab "
                             "profile's).")
    parser.add_argument('--plugin-repo', default=None, metavar="URL",
                        help="With --update-plugin, its git repository (default: the lab profile's).")
    parser.add_argument('--plugin-branch', default=None, metavar="NAME",
                        help="With --update-plugin, the branch its clone follows (default: the lab profile's).")
    parser.add_argument('--plugin-profile', default=None, metavar="PATH",
                        help="With --update-plugin, the lab profile's path in the plugin (default: the lab profile's).")
    parser.add_argument('--profile-digest', default=None, metavar="DIGEST",
                        help="With --update-plugin, the digest of the cluster's newest lab profile (the reminder's).")
    parser.add_argument('--cluster-host', default=None, metavar="ALIAS",
                        help="With --update-plugin, the cluster's ssh alias, to relay a newer lab profile (the "
                             "reminder's).")
    parser.add_argument('--cluster-cu', default=None, metavar="PATH",
                        help="With --update-plugin, cu's path on the cluster (the reminder's).")
    parser.add_argument('--profile-dest', default=None, metavar="FILE",
                        help="With --update-plugin, where on the cluster a newer lab profile is copied to (the "
                             "reminder's).")
    parser.add_argument('--update-branch', type=str, default=None, help="With --update, install from this branch (default: the one CompUtils was installed from, else dev).")

    # For agents and scripts (agent.py): any action
    agentGroup = parser.add_argument_group("for agents and scripts")
    agentGroup.add_argument('--json', action='store_true',
                            help="Print one JSON report on stdout (messages go to stderr). With -st, one snapshot.")
    agentGroup.add_argument('--answer', action='append', default=[], metavar="KEY=VALUE",
                            help="Answer a question in advance (a run without a TTY stops at an unanswered one, exit 3).")
    agentGroup.add_argument('--dry-run', action='store_true',
                            help="Write the inputs and job scripts, but submit nothing.")
    agentGroup.add_argument('--ssh-host', default=None, metavar="ALIAS",
                            help="With -agent: the name the agent's computer reaches this cluster by (its ssh alias).")
    agentGroup.add_argument('--local-cu', default=None, metavar="PATH",
                            help="With -agent: CompUtils' cu on the agent's own computer (with --local-python), "
                                 "recorded in the skill so setup never runs again.")
    agentGroup.add_argument('--local-python', default=None, metavar="PATH",
                            help="With -agent: CompUtils' Python on the agent's own computer (with --local-cu).")
    agentGroup.add_argument('--no-local', action='store_true',
                            help="With -agent: the human chose not to install CompUtils on their own computer "
                                 "(recorded in the skill, never offered again).")
    agentGroup.add_argument('--write-skill', default=None, metavar="PATH",
                            help="With -agent: write SKILL.md directly to PATH in UTF-8 without BOM (avoids shell "
                                 "redirection encoding bugs such as PowerShell UTF-16).")

    return parser


def _LocalInstall(args):
    """-agent's record of CompUtils on the agent's own computer (agentskill.LocalInstall), checked: both paths or
    --no-local, and nothing the skill (plain ASCII) or an ssh command line (no ", $ or backticks) can't carry."""
    from .agentskill import LocalInstall
    if args.no_local:
        if args.local_cu is not None or args.local_python is not None:
            raise agent.UsageError("--no-local can't go with --local-cu or --local-python.")
        return LocalInstall(declined=True)
    if (args.local_cu is None) != (args.local_python is None):
        raise agent.UsageError("--local-cu and --local-python go together.")
    if args.local_cu is None:
        return LocalInstall()
    for flag, path in (("--local-cu", args.local_cu), ("--local-python", args.local_python)):
        if not path.strip() or not path.isascii() or any(character in path for character in '"$`'):
            raise agent.UsageError(f"{flag} takes a plain ASCII path, with no double quotes, $ or backticks.")
    return LocalInstall(args.local_cu.strip(), args.local_python.strip())


def ParseCLI(argv: list[str]) -> Intent:
    """Parse CLI args into a validated, finalized Intent.

    Sub-prompts (stalk-loop confirm, cube options, rerun keylist order,
    goodvibes wizard) happen here, populating the draft before validation.
    """
    args  = BuildParser().parse_args(argv)
    draft = IntentDraft()
    # Before any question below can be asked
    agent.SetAnswers(args.answer)
    agent.dryRun = args.dry_run

    # Set the action from whichever action flag was given
    # Given, not truthy: a bare -gv parses as []
    flag = next((dest for dest in ACTION_FLAGS if getattr(args, dest) not in (None, False)), None)
    if flag is None and not args.stalk and not args.dismiss and args.wait is None:
        raise agent.UsageError("No action specified. Run `cu --help` for usage.")
    # -st on its own stalks every tracked job (--dismiss and --wait are -st's too)
    draft.action = ACTION_FLAGS[flag] if flag else Action.STALK

    # File-bearing actions: expand globs if the shell didn't, collect all files
    if draft.action in FILE_ACTIONS:
        # A bare -gv reads every output in the CWD, as GoodVibes itself is usually run (-opt and -xyz take none with
        # --smiles)
        given = getattr(args, flag)
        for entry in given or ([f"*{Defaults.outputExtension}"] if draft.action == Action.GOODVIBES else []):
            if any(c in entry for c in ("*", "?", "[")):
                draft.files.extend(Path(p) for p in glob.glob(entry))
            else:
                draft.files.append(Path(entry))

    # Single-file actions
    if args.excel:
        draft.excelInputFile = Path(args.excel)
    if args.profile:
        draft.profileFile = Path(args.profile).expanduser()
    if args.refresh is not None:
        draft.refreshScope = args.refresh
    if args.environment is not None:
        if len(args.environment) > 2:
            raise agent.UsageError("-env takes at most a job and an environment, e.g. '-env install debug'.")
        job, draft.environmentVariant = (args.environment + ["", ""])[:2]
        draft.environmentJob = job.lower()
    gvFlags = [args.qh, args.cutoff, args.entropy, args.temperature, args.concentration, args.scale, args.gv_allow,
               args.gv_keys]
    siFlags = [args.opt_label, args.sp_label, args.phase, args.free, args.output, args.species]
    if any(value is not None for value in gvFlags) and draft.action != Action.GOODVIBES:
        raise agent.UsageError("--qh, --cutoff, --entropy, --temperature, --concentration, --scale, --gv-allow and "
                               "--gv-keys go with -gv.")
    if any(value is not None for value in siFlags) and draft.action != Action.SI_SCRAPER:
        raise agent.UsageError("--opt-label, --sp-label, --phase, --free, --output and --species go with -si.")
    if args.spc is not None and draft.action not in (Action.GOODVIBES, Action.SI_SCRAPER):
        raise agent.UsageError("--spc goes with -gv or -si.")
    localFlags = (args.local_cu is not None, args.local_python is not None, args.no_local)
    if (args.ssh_host is not None or args.write_skill is not None or any(localFlags)) and draft.action != Action.AGENT:
        raise agent.UsageError("--ssh-host, --write-skill, --local-cu, --local-python and --no-local go with -agent.")
    if draft.action == Action.AGENT:
        draft.agentTopic, draft.agentSshHost = args.agent.strip().lower(), args.ssh_host or ""
        draft.agentLocal = _LocalInstall(args)
        if args.write_skill is not None:
            if draft.agentTopic not in ("", "skill"):
                raise agent.UsageError("--write-skill writes SKILL.md only (omit TOPIC).")
            if not args.write_skill.strip():
                raise agent.UsageError("--write-skill requires a non-empty file path.")
            draft.agentWriteSkill = args.write_skill.strip()
    if draft.action == Action.SI_SCRAPER:
        draft.siOptLabel, draft.siSpLabel, draft.siOutput = args.opt_label, args.sp_label, args.output
        draft.siPhase = args.phase if args.phase is not None else draft.siPhase
        draft.siFree = args.free or "qh"
        draft.siSpecies = [name.strip() for name in args.species.split(",") if name.strip()] if args.species else None
        if args.spc is not None and args.spc.lower() == "none":
            raise agent.UsageError("-si needs the single point files (its SP lines are theirs): --spc none goes with -gv.")
        draft.singlePointPattern = args.spc.lstrip("_") if args.spc else None
    # A SMILES instead of a file (-opt, -xyz); --name names what it makes
    draft.smiles, draft.rdkitConformers, draft.rdkitConformer = args.smiles, args.rdkit_conformers, args.rdkit_conformer
    if args.xyz is not None:
        draft.optName = args.name
        if args.write_eif is not None:
            draft.optCharge, draft.optMultiplicity = args.charge, args.mult
    # -crest's settings: -opt's flags where they mean the same, its own constraints. A CREST output's re-run takes the
    # constraints too
    if args.crest is not None:
        draft.optMethod, draft.optRoute, draft.optName = args.method, args.route, args.name
        draft.optCharge, draft.optMultiplicity = args.charge, args.mult
        if args.spin is not None or args.modred:
            raise agent.UsageError("--spin and --modred go with -opt (xTB has no broken-symmetry singlets; CREST takes "
                                   "--constrain).")
    if args.constrain is not None:
        path = Path(args.constrain.strip()).expanduser()
        draft.crestConstrain = path.read_text() if path.is_file() else args.constrain
    draft.crestForceConstant = args.force_constant
    # The inputs' own resources (-opt, -sp, -b, -re; Validate refuses them elsewhere: an input as written has its own)
    draft.cpus, draft.memoryRatio, draft.slurmMem = args.cpus, args.memory, args.slurm_mem
    if args.fail_dir is not None:
        draft.failDir = args.fail_dir.strip()
    # The Neva-Touch Scheduler's next job: -opt's, and each optimizing re-run's
    thenFlags = any(value is not None for value in (args.then_sp, args.sp_cpus, args.sp_memory, args.sp_method,
                                                    args.sp_route, args.sp_wall_time, args.sp_partition,
                                                    args.sp_cluster)) or args.sp_nbo or args.sp_checkpoint
    if args.optimize is not None or args.rerun is not None or args.curse is not None:
        draft.optThenSP, draft.optSpCpus, draft.optSpMemory = args.then_sp, args.sp_cpus, args.sp_memory
        draft.optSpMethod, draft.optSpRoute, draft.optSpWallTime = args.sp_method, args.sp_route, args.sp_wall_time
        draft.optSpPartition, draft.optSpCluster = args.sp_partition, args.sp_cluster
        draft.optSpNbo, draft.optSpCheckpoint = args.sp_nbo, args.sp_checkpoint
    elif thenFlags and not args.neva_touch:
        raise agent.UsageError("--then-sp and --sp-* go with -opt, -re or -curse.")
    if args.optimize is not None:
        draft.optMethod, draft.optRoute, draft.optName = args.method, args.route, args.name
        draft.optCharge, draft.optMultiplicity, draft.optSpin = args.charge, args.mult, args.spin
        for entry in args.modred:
            stage, separator, lines = entry.partition("=")
            if not separator or not stage.strip().isdigit():
                raise agent.UsageError(f"--modred takes STAGE=LINES, e.g. 1='B 1 2 F' (got '{entry}').")
            path = Path(lines.strip()).expanduser()
            draft.optModRed[int(stage)] = (path.read_text() if path.is_file()
                                           else "\n".join(line.strip() for line in lines.split(";") if line.strip()))
    elif args.curse is not None:
        draft.optMethod, draft.optRoute, draft.optName = args.method, args.route, args.name
        draft.optCharge, draft.optMultiplicity, draft.optSpin = args.charge, args.mult, args.spin
        draft.curseSkipCrest = True if args.skip_crest else None
        draft.curseDedupe = args.dedupe
        draft.curseCrestMethod = args.crest_method
        draft.curseTsHessian = args.ts_hessian
        draft.curseStructureType = args.structure_type
    elif args.rerun is not None and args.method is not None:
        # -re's corrected route, by Optimization Method
        draft.reRunMethod = args.method
    curseOnlyFlags = (args.skip_crest or None, args.dedupe, args.crest_method, args.ts_hessian, args.structure_type)
    if any(value is not None for value in curseOnlyFlags) and draft.action != Action.CURSE:
        raise agent.UsageError("--skip-crest, --dedupe/--no-dedupe, --crest-method, --ts-hessian and "
                               "--structure-type go with -curse.")
    allowCharge = args.xyz is not None and args.write_eif is not None
    if args.optimize is None and args.crest is None and args.curse is None and (any(value is not None for value in (
            args.method if args.rerun is None else None,
            args.charge if not allowCharge else None,
            args.mult if not allowCharge else None,
            args.spin,
            args.name if args.xyz is None else None)) or args.modred):
        if not args.neva_touch:
            raise agent.UsageError("--charge, --mult, --name go with -opt, -crest or -curse; --spin and --modred with "
                                   "-opt/-curse; --method with -opt, -crest, -curse or -re.")
    if any(value is not None for value in (args.top, args.ewin, args.write_eif)) and draft.action not in (
            Action.OPTIMIZE, Action.XYZ, Action.SCRAPE, Action.CURSE):
        raise agent.UsageError("--top, --ewin and --write-eif go with -opt, -xyz or -curse (--top also works with -scrape --nbo).")
    if (args.int_method is not None or args.ts_method is not None) and draft.action not in (
            Action.OPTIMIZE, Action.CURSE):
        raise agent.UsageError("--int-method and --ts-method go with -opt or -curse.")
    draft.eifTop = args.top
    draft.eifEwin = args.ewin
    draft.eifWrite = args.write_eif.strip() if args.write_eif is not None else None
    draft.optIntMethod = args.int_method
    draft.optTsMethod = args.ts_method
    # -sp's route of your own (a Neva-Touch Scheduler chain step's too)
    if args.route is not None and args.optimize is None and args.crest is None:
        from .catalog import UnknownSelectors
        unknown = UnknownSelectors(args.route)
        if unknown:
            raise agent.UsageError(f"--route: unknown selector {', '.join(unknown)}.")
        draft.route = args.route
    if args.no_gates and args.optimize is None and args.rerun is None and args.curse is None and not args.neva_touch:
        raise agent.UsageError("--no-gates goes with -opt, -re or -curse.")
    draft.noGates = bool(args.no_gates)
    if args.neva_touch:
        draft.nevaTouchStep, output, draft.nevaTouchJob = args.neva_touch
        draft.files = [Path(output)]
        draft.cpus, draft.memoryRatio = args.cpus, args.memory
        draft.reRuns, draft.firstStage = args.reruns, args.first_stage
        draft.rerunCounts = args.rerun_counts or ""
        draft.chain = args.chain

    scrapeFlags = (args.find, args.latest, args.earliest, args.all or None, args.after or None, args.before or None,
                   args.until, args.case or None, args.nbo, args.atoms, args.donor, args.acceptor, args.pair,
                   args.nbo_min, None if args.nbo_spin == "all" else args.nbo_spin)
    if any(value is not None for value in scrapeFlags) and draft.action != Action.SCRAPE:
        raise agent.UsageError("--find, --latest, --earliest, --all, --after, --before, --until, --case and "
                               "--nbo options go with -scrape.")
    if draft.action == Action.SCRAPE:
        draft.scrapeFind, draft.scrapeUntil, draft.scrapeCase = args.find, args.until, args.case
        draft.scrapeFirst, draft.scrapeAfter, draft.scrapeBefore = args.earliest, args.after, args.before
        draft.scrapeLast = None if args.all or args.earliest is not None else (1 if args.latest is None else args.latest)
        draft.scrapeNboProp = args.nbo
        draft.scrapeNboAtoms = args.atoms
        draft.scrapeNboDonor = args.donor
        draft.scrapeNboAcceptor = args.acceptor
        draft.scrapeNboPair = args.pair
        draft.scrapeNboMin = args.nbo_min
        draft.scrapeNboSpin = args.nbo_spin
    if (args.keywords is not None or args.extract) and draft.action != Action.GENNBO:
        raise agent.UsageError("--keywords and --extract go with -gennbo.")
    if draft.action == Action.GENNBO:
        draft.gennboKeywords = args.keywords
        draft.gennboExtract = bool(args.extract)
    if args.cancel:
        draft.cancelJobs = list(args.cancel)

    configFlags = (args.set, args.unset, args.section, args.unset_section, args.add_entry, args.remove_entry,
                   args.spin_state, args.unset_spin_state)
    if any(configFlags) and draft.action != Action.CONFIG:
        raise agent.UsageError("--set, --unset, --section, --unset-section, --add-entry, --remove-entry, "
                               "--spin-state and --unset-spin-state go with -config.")
    if draft.action == Action.CONFIG:
        draft.setValues = list(args.set)
        draft.unsetKeys = list(args.unset)
        draft.sections = list(args.section)
        draft.unsetSections = list(args.unset_section)
        draft.addEntries = list(args.add_entry)
        draft.removeEntries = list(args.remove_entry)
        draft.spinStates = list(args.spin_state)
        draft.unsetSpinStates = list(args.unset_spin_state)

    # Modifiers
    draft.dismiss       = args.dismiss or []
    draft.wait          = args.wait
    draft.waitMode      = args.wait_mode
    draft.stalk         = args.stalk
    draft.checkpoint    = args.checkpoint
    draft.nbo7          = args.nbo7
    draft.indexOverride = args.override
    draft.wallTime, draft.partition, draft.cluster = args.wall_time, args.partition, args.cluster
    # Only a line the cluster's submission header has can take one (Bridges2's sends no -M)
    resourceOverrides = (("--wall-time", "wallTime", args.wall_time), ("--partition", "partition", args.partition),
                         ("--cluster", "cluster", args.cluster), ("--sp-wall-time", "wallTime", args.sp_wall_time),
                         ("--sp-partition", "partition", args.sp_partition),
                         ("--sp-cluster", "cluster", args.sp_cluster))
    if any(value is not None for _, _, value in resourceOverrides):
        from .jobs import HeaderSends
        for flag, key, value in resourceOverrides:
            if value is not None and not HeaderSends(key):
                raise agent.UsageError(f"{flag} has nothing to set: {Defaults.hpcType}'s submission header has no line "
                                       f"for it (slurm.toml's submissionList).")
    draft.updateBranch  = args.update_branch
    draft.pluginDir     = args.plugin_dir
    draft.pluginUpdater = args.plugin_updater
    draft.pluginRepo    = args.plugin_repo
    draft.pluginBranch  = args.plugin_branch
    draft.pluginProfile = args.plugin_profile
    draft.profileDigest = args.profile_digest
    draft.profileDest   = args.profile_dest
    draft.clusterHost   = args.cluster_host
    draft.clusterCu     = args.cluster_cu

    # Sub-prompts — preserved from current CLI behavior. With --json, or with nobody at a terminal to answer (an agent's
    # ssh call), -st is one snapshot: never a loop, so never the loop question (nor with --dismiss or --wait)
    from . import prompts
    if draft.stalk and prompts.interactive and not agent.jsonOutput and not draft.dismiss and draft.wait is None and draft.waitMode is None:
        draft.stalkLoop = AskBool("Enable stalk looping (i.e. re-initialize until all jobs terminate)?", "Y", key="stalk-loop")

    if draft.action == Action.CUBE:
        keyText = AskStr("Enter the list of options you want for cube files generated, separated by spaces (e.g. Pot Den"
                         " Val Spin or Range)", key="cube-options")
        keyList = keyText.split()
        for key in keyList:
            try:
                option = CubeOption(key)
            except ValueError:
                agent.Warn(f"Unknown cube option: {key} (ignoring)")
                continue
            draft.cubeOptions.append(option)
        if not draft.cubeOptions:
            raise agent.UsageError(f"No known cube option given (choose from "
                                   f"{' '.join(option.value for option in CubeOption)}).")
        if CubeOption.RANGE in draft.cubeOptions:
            draft.orbitalRange = AskStr("Enter the range of MOs you want printed (e.g. 10-15)", key="orbital-range")

    if draft.action == Action.GOODVIBES:
        from . import prompts
        from .analysis import AllowArgument, goodVibesInteractive, GoodVibesDefaults, SelectionSuffix
        if prompts.interactive and all(value is None for value in gvFlags) and args.spc is None:
            goodVibesInteractive(draft)
        else:
            # The GoodVibes Builder's starting values, then the flags: what an agent (or a script) runs
            detected = SelectionSuffix(draft.files) or Defaults.singlePointExtra.lstrip("_")
            GoodVibesDefaults(draft, detected)
            if args.qh is not None:
                draft.headGordonEnthalpy = args.qh
            if args.cutoff is not None:
                draft.freqCutoff = args.cutoff
            if args.entropy is not None:
                if args.entropy not in ("grimme", "truhlar"):
                    raise agent.UsageError(f"--entropy takes grimme or truhlar (got '{args.entropy}').")
                draft.truhlarEntropy = args.entropy == "truhlar"
            if args.temperature is not None:
                draft.tempCorrection = args.temperature
            if args.concentration is not None:
                draft.concCorrection = args.concentration
            if args.scale is not None:
                try:
                    draft.vibeScale = None if args.scale.lower() == "auto" else float(args.scale)
                except ValueError:
                    raise agent.UsageError(f"--scale takes a number or auto (got '{args.scale}').") from None
            if args.spc is not None:
                draft.singlePointPattern = None if args.spc.lower() == "none" else args.spc.lstrip("_")
            if args.gv_allow is not None:
                draft.allowDifferences = AllowArgument(args.gv_allow)
            draft.extraKeys = args.gv_keys

    # Validate
    errors = draft.Validate()
    if errors:
        raise agent.UsageError(" ".join(errors))

    return draft.Finalize()