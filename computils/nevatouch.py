"""The Neva-Touch Scheduler: a job's next step, taken once the job ends, so the main pipeline (Opt → SP) runs on its own.

An NTS job's SLURM script ends with a hook (HookLines): once the program has ended, the job itself runs
`cu --neva-touch STEP OUTPUT JOBID` in its folder, so the folder's Global/Project config applies as for any cu run.
RunStep takes the step: SP submits the single point (exactly what `cu -sp OUTPUT` makes) when the job ended normally,
and the single point's own hook (Done) reports the chain complete. An opt that ran out of optimizer steps is re-run
instead: its own input from the stage that ran out onward, with its last geometry (jobs.RestartInputText), up to
ntsReRunLimit times per stage, its hook the same SP step. Whoever takes a step sends its one message.

The hook is the job's own; a stalker only steps in after the job has left the queue (the hook is over by then) for a
step it didn't take: refused (e.g. no sbatch on compute nodes), killed, or never run. It runs the same command
(FireStep), as a run of its own in the job's folder, so a stalker's own CWD and config are never touched."""
import json, os, shlex, subprocess, time, traceback
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from rich.markup import escape

from .actions  import NTS_BARRIER, NTS_DONE, NTS_FANOUT
from .console  import console
from .datafile import RecordEndings
from .defaults import Defaults
from .diagnose import (CAT_OUT_OF_STEPS, CollectWarnings, DiagnoseOutput, DiagnosePreSpGates, Diagnosis,
                       IMAG_FREQ_GATE, INTERNAL_COORD_CRASH, OOM_KILL, OSS_COLLAPSE, OUT_OF_STEPS, SCF_FAILURE,
                       WALLTIME_TIMEOUT)
from .environment import StablePython, SwapGuard
from .fileops  import (ExtractCoords, ExtractFrom, ExtractResources, ExtractTermination, ExtractProgram, HasContent,
                       InputRoutes, MapFile, StageCount, ReRunNameIn, fileCreation, TERMINATION_TAIL)
from .intent   import NevaTouchIntent, SinglePointIntent, RunIntent
from .notify   import NotifyPersonal
from .recover  import (DisplaceAlongImaginaryModes, EscalateGaussianMemory, EscalateOrcaMemory,
                       MutateRouteForInternalCoord, MutateRouteForOss, MutateRouteForScf, MutateRouteForTsCalcFc,
                       NextWallTime)
from .stalk    import (TrackedJob, Stage, LoadTracked, TrackJobs, UpdateTracked, EndingMessage, ReadEnding, SUBMITTED,
                       FAILED, STOPPED, CHAIN_COMPLETE, RERUN, GAVE_UP, HALTED, BY_HOOK, BY_STALKER, NTS_LOG)

# The job ID in a hook's command: the shell fills it in, so the hook names its own job (its record); a stalker's copy
# of the command has the real ID
JOB_ID = "$SLURM_JOB_ID"
# How long a stalker waits for a step it takes (seconds)
FIRE_TIMEOUT = 600
# How long a hook waits for its job's record, which the submitting run saves just after sbatch (seconds)
RECORD_WAIT = 10
# The chain's steps, written next to the job's input at submission (<name>.chain.json) and named by its hook
CHAIN_SUFFIX = ".chain.json"
CHAIN_VERSION = 1
# A chain step's kinds: a single point of the job's last geometry (later: Freq, ...)
STEP_SP = "SP"


@dataclass
class ChainStep:
    """One step of a Neva-Touch Scheduler chain: the next job, written once the job before it ends (an SP as `cu -sp`
    writes one: its geometry, charge, multiplicity and spin read from that job's output). name: the method's label;
    route: its entry as written (tags, [spin groups] and '->' stages kept). wallTime/partition/cluster: None for the
    config's. Saved as JSON, so a person or an agent can read what is coming."""
    kind:        str
    name:        str
    route:       str
    cpus:        int | None   = None
    memoryRatio: float | None = None
    wallTime:    str | None   = None
    partition:   str | None   = None
    cluster:     str | None   = None
    nbo:                 bool         = False
    checkpoint:          bool         = False
    gates:               bool         = True
    expectedConstraints: list[str]    = field(default_factory=list)
    isTs:                bool | None  = None
    expectedSpin:        str          = ""
    blocks:              list[str]    = field(default_factory=list)
    explicitCpus:        bool         = False

    @classmethod
    def FromRecord(cls, record: dict) -> "ChainStep":
        # Known fields only, so a chain a newer CompUtils wrote still loads
        known = {entry.name for entry in fields(cls)}
        return cls(**{name: value for name, value in record.items() if name in known})


def ChainPath(inputPath: Path) -> Path:
    """Where a job's chain is kept: beside its input, named after it (8a.gjf -> 8a.chain.json)."""
    return inputPath.with_name(inputPath.stem + CHAIN_SUFFIX)

def WriteChain(path: Path, steps: list[ChainStep]) -> None:
    from . import agent
    path.write_text(json.dumps({"version": CHAIN_VERSION, "steps": [asdict(step) for step in steps]}, indent=1) + "\n")
    agent.Written(path)

def ReadChain(path: Path) -> tuple[list[ChainStep], str]:
    """(the chain's steps, '') or ([], why it can't be read)."""
    try:
        record = json.loads(Path(path).read_text())
        steps = [ChainStep.FromRecord(step) for step in record.get("steps", [])]
    except (OSError, ValueError, TypeError, AttributeError) as error:
        return [], f"the chain file {Path(path).name} can't be read ({error})"
    return (steps, "") if steps else ([], f"the chain file {Path(path).name} has no steps")


def HookCommand(step: str, output: Path, cpus: int | None = None, memoryRatio: float | None = None, reRuns: int = 0,
                firstStage: int = 1, wallTime: str | None = None, partition: str | None = None,
                cluster: str | None = None, chain: str | None = None, noGates: bool = False,
                rerunCounts: str = "") -> list[str]:
    """The hook's command: this CompUtils (its own interpreter, so neither PATH nor `module purge` matters), the step,
    the job's output, its ID, the resources of the job the step submits (None: the config's) and, for a re-run, its
    count and the original stage it starts at (so a hook without its record still counts right). wallTime/partition/
    cluster are the job's own SLURM settings (None: the config's), which a re-run of it repeats. chain: the job's chain
    file (ChainPath), whose next step is what this step submits; without one (a hook written before chains), the SP is
    Single Point Methods' first entry with --cpus/--memory and the config's SLURM settings."""
    # <env>/bin/python, not python3.11: a queued job's hook still runs after its environment is rebuilt on a new Python
    command = [StablePython(), "-m", "computils", "--neva-touch", step, str(output), JOB_ID]
    if cpus is not None:
        command += ["--cpus", str(cpus)]
    if memoryRatio is not None:
        command += ["--memory", f"{memoryRatio:g}"]
    if reRuns:
        command += ["--reruns", str(reRuns)]
    if rerunCounts:
        command += ["--rerun-counts", rerunCounts]
    if noGates:
        command += ["--no-gates"]
    if firstStage != 1:
        command += ["--first-stage", str(firstStage)]
    for flag, value in (("--wall-time", wallTime), ("--partition", partition), ("--cluster", cluster),
                        ("--chain", chain)):
        if value:
            command += [flag, value]
    return command


def _ParseRerunCounts(raw: str, legacyReRuns: int = 0) -> dict[str, int]:
    counts: dict[str, int] = {}
    if raw:
        for part in raw.split(","):
            key, sep, val = part.partition("=")
            if sep and key.strip() and val.strip().isdigit():
                counts[key.strip()] = int(val.strip())
    elif legacyReRuns > 0:
        counts[CAT_OUT_OF_STEPS] = legacyReRuns
    return counts


def _FormatRerunCounts(counts: dict[str, int]) -> str:
    return ",".join(f"{key}={val}" for key, val in sorted(counts.items()) if val > 0)

def HookLines(command: list[str], folder: Path, log: Path, beforeHook: str = "") -> str:
    """The end of an NTS job's script, after its program line. The program's exit status stays the job's. The hook runs
    in a subshell (ORCA's EXIT trap copies results from the scratch folder it is in), and everything it prints goes to
    the log: SLURM -o is the job's own output, which the stalker, GoodVibes and cclib read."""
    words = " ".join(f'"{word}"' if word == JOB_ID else shlex.quote(word) for word in command)
    guard = shlex.quote(str(SwapGuard()))
    # Note: folder may be a shell variable like $SLURM_SUBMIT_DIR (never single-quote $ in that case)
    folderStr = str(folder)
    quotedFolder = f'"{folderStr}"' if "$" in folderStr else shlex.quote(folderStr)
    logStr = f'"$SLURM_SUBMIT_DIR/{log.name}"' if "$" in folderStr else shlex.quote(str(log))
    return ("status=$?\n"
            + beforeHook
            + f"# Neva-Touch Scheduler: this chain's next step, once the program has ended. Its messages go to {log.name},"
            " never into the job's own output\n"
            f"# While CompUtils' environment is being swapped for an updated one (cu -env), wait (up to 10 minutes)\n"
            f"for i in $(seq 60); do [ -e {guard} ] || break; sleep 10; done\n"
            f"( cd {quotedFolder} && {words} ) >> {logStr} 2>&1\n"
            "exit $status\n")


# ─── Taking a step (the hook, or a stalker's FireStep) ────────────────

def _FindJob(jobID: str, output: Path, wait: bool) -> TrackedJob | None:
    """The job's record: by ID, the one with this output first (two clusters can share an ID). A hook may run before
    the submitting run has saved it, so the hook waits a little."""
    for _ in range(RECORD_WAIT * 2 if wait else 1):
        matches = [job for job in LoadTracked() if job.jobID == jobID]
        if matches:
            return next((job for job in matches if Path(job.outputPath) == output), matches[0])
        if wait:
            time.sleep(0.5)
    return None

def _SubmitSinglePoint(intent: NevaTouchIntent, output: Path) -> TrackedJob | None:
    """The single point of a finished opt, through the one execution path (what `cu -sp OUTPUT` runs): the chain's next
    step (its method, resources and SLURM settings), else (a hook from before chains) Single Point Methods' first entry
    with the resources the hook carries. Its own hook ends the chain. None if it wasn't submitted (the chain file,
    genFile or sbatch said why)."""
    from .dispatch import Dispatch
    if intent.chain:
        steps, problem = ReadChain(Path(intent.chain))
        if problem:
            console.print(f"[error]Nothing was submitted: {escape(problem)}.[/error]")
            return None
        step = steps[0]
        spRoute, spBlocks = step.route, list(step.blocks)
        try:
            from .curse import ApplyOpenShellSpStability
            from .dispatch import _LoadMolecule
            optMol = _LoadMolecule(output)
            if optMol is not None:
                spRoute, spBlocks = ApplyOpenShellSpStability(
                    spRoute, spBlocks, optMol.spinState, int(optMol.multiplicity or 1), nbo=step.nbo
                )
        except Exception:
            pass
        spIntent = SinglePointIntent(files=[output], nevaTouch=NTS_DONE, route=spRoute, cpus=step.cpus,
                                     memoryRatio=step.memoryRatio, nbo7=step.nbo, checkpoint=step.checkpoint,
                                     wallTime=step.wallTime, partition=step.partition, cluster=step.cluster,
                                     blocks=spBlocks, explicitCpus=step.explicitCpus)
        console.print(f"[info]The chain's next step: {step.kind}, {escape(step.name)} ({escape(spRoute)}).[/info]")
    else:
        spIntent = SinglePointIntent(files=[output], nevaTouch=NTS_DONE, cpus=intent.cpus,
                                     memoryRatio=intent.memoryRatio)
    try:
        submitted = Dispatch(spIntent)
    except Exception:
        console.print(traceback.format_exc(), markup=False, highlight=False)
        return None
    return submitted[0] if submitted else None

def _ReRunName(output: Path) -> str:
    """The re-run's name, as `cu -re` names one (8a -> 8a_re -> 8a_re2), past any job that has run here (has an output).
    An input alone is rewritten, as `cu -re` does: e.g. one a refused hook wrote, which the fallback then submits."""
    return ReRunNameIn(output.stem, output.parent)

def _DetectInputPath(output: Path, programHint: str = "") -> tuple[Path | None, str]:
    candidates = ([output.with_suffix(programHint)] if programHint else []) + [
        output.with_suffix(Defaults.gaussianExtension),
        output.with_suffix(Defaults.orcaExtension),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand, cand.suffix
    return None, programHint


def _SubmitReRun(intent: NevaTouchIntent, output: Path, stage: int, originalStage: int,
                 count: int, routeTransform=None, extraOrcaBlock: str = "",
                 overrideCoords: list[str] | None = None, cpus: int | None = None,
                 memoryRatio: float | None = None, wallTime: str | None = None,
                 rerunCounts: str = "", programHint: str = "") -> tuple[TrackedJob | None, str]:
    """Re-run a job from `stage` (`jobs.RestartInputText`) with optional route/coordinate/resource modifications."""
    from .dispatch import Dispatch, _LoadMolecule
    from .jobs     import RestartInputText
    molecule = _LoadMolecule(output, "_failed")
    if molecule is None:
        fallbackInput, _ = _DetectInputPath(output, programHint)
        if fallbackInput is not None:
            molecule = _LoadMolecule(fallbackInput, "_failed")
    if molecule is None:
        return None, f"no geometry in {output.name}"
    if overrideCoords is not None:
        molecule.coordinateList = list(overrideCoords)
    program = molecule.sourceProgram or programHint
    name = _ReRunName(output)
    inputPath = output.with_suffix(program) if program else _DetectInputPath(output)[0]
    if inputPath is None:
        return None, f"input file for {output.name} is missing"
    text, problem = RestartInputText(inputPath, program, stage, molecule, output.stem, name,
                                     routeTransform=routeTransform, extraOrcaBlock=extraOrcaBlock,
                                     cpus=cpus, memoryRatio=memoryRatio)
    if problem:
        return None, problem
    newInputPath = fileCreation(name, program)
    newInputPath.write_text(text)
    console.print(f"[info]Wrote {newInputPath}: stage {originalStage} onward, from {output.name}.[/info]")
    reRun = RunIntent(files=[newInputPath], nevaTouch=intent.step, cpus=cpus, memoryRatio=memoryRatio,
                      nextCpus=intent.cpus, nextMemoryRatio=intent.memoryRatio,
                      reRuns=count, firstStage=originalStage,
                      wallTime=wallTime if wallTime is not None else intent.wallTime,
                      partition=intent.partition, cluster=intent.cluster, chain=intent.chain,
                      noGates=intent.noGates, rerunCounts=rerunCounts)
    try:
        submitted = Dispatch(reRun)
    except Exception:
        console.print(traceback.format_exc(), markup=False, highlight=False)
        return None, f"see {output.stem}{NTS_LOG}"
    return (submitted[0], "") if submitted else (None, f"see {output.stem}{NTS_LOG}")


def _StageRoute(inputPath: Path, program: str, stage: int) -> str:
    if not inputPath.is_file() or not program:
        return ""
    with MapFile(inputPath) as data:
        routes = InputRoutes(data, program)
    return routes[stage - 1] if 1 <= stage <= len(routes) else (routes[-1] if routes else "")


def _ExecuteRecovery(intent: NevaTouchIntent, output: Path, job: TrackedJob, diag: Diagnosis,
                     stage: int, originalStage: int, nextCounts: dict[str, int]) -> tuple[str, str, str]:
    """Apply Tier 1 recovery for `diag`. Returns `(outcome, nextJob, note)`."""
    countsStr = _FormatRerunCounts(nextCounts)
    totalCount = sum(nextCounts.values())
    inputPath, program = _DetectInputPath(output, job.program or diag.program)
    atomCount = 0
    if inputPath is not None:
        try:
            with MapFile(output if HasContent(output) else inputPath) as data:
                atomCount = len(ExtractCoords(data, program)[0]) if program else 0
        except OSError:
            atomCount = 0

    routeTransform = None
    extraBlock = ""
    overrideCoords = None
    newCpus: int | None = None
    newRatio: float | None = None
    newWall: str | None = None
    note = ""

    if diag.code == OUT_OF_STEPS:
        note = "out of optimizer steps"
    elif diag.code == WALLTIME_TIMEOUT:
        newWall = NextWallTime(intent.wallTime)
        if newWall is None:
            return HALTED, "", f"already at maximum walltime ({Defaults.ntsMaxWallTime}h)"
        note = f"walltime timeout -> {newWall}h"
    elif diag.code == OOM_KILL:
        if inputPath is None or not program:
            return HALTED, "", "missing input file for OOM resource escalation"
        curCpus, curRam = ExtractFrom(inputPath, ExtractResources, program, empty=(Defaults.CPU, 2))
        curRatio = max(1.0, (curRam - int(Defaults.memoryBuffer)) / max(1, curCpus))
        if program == Defaults.orcaExtension:
            scaled = EscalateOrcaMemory(
                curCpus, curRatio, diag.details.get("memPerIJPairMB"),
                diag.details.get("memAvailableMB"), intent.wallTime,
            )
            if scaled is None:
                return HALTED, "", f"ORCA memory exceeds ntsMaxNodeMemoryGB ({Defaults.ntsMaxNodeMemoryGB} GB) even at {Defaults.ntsMinCpus} cores (use high-mem or CIM)"
            newCpus, newRatio, newWall = scaled
            note = f"ORCA OOM -> {newCpus} cores, {newRatio:g} GB/core" + (f", {newWall}h" if newWall else "")
        else:
            scaledG = EscalateGaussianMemory(curCpus, curRatio)
            if scaledG is None:
                return HALTED, "", f"Gaussian OOM exceeded ntsMaxMemoryRatio ({Defaults.ntsMaxMemoryRatio} GB/core)"
            newCpus, newRatio = scaledG
            note = f"Gaussian OOM -> {newCpus} cores, {newRatio:g} GB/core"
    elif diag.code == INTERNAL_COORD_CRASH:
        if inputPath is None or not program:
            return HALTED, "", "missing input file for L103 recovery"
        curRoute = _StageRoute(inputPath, program, stage)
        mutated = MutateRouteForInternalCoord(curRoute, atomCount)
        if mutated is None:
            return HALTED, "", "internal coordinate crash already tried fallback coordinate system"
        newRoute, label = mutated
        routeTransform = lambda r, _p=atomCount: (MutateRouteForInternalCoord(r, _p) or (newRoute,))[0]
        note = f"internal coord crash -> {label}"
    elif diag.code == SCF_FAILURE:
        if inputPath is None or not program:
            return HALTED, "", "missing input file for SCF escalation"
        curRoute = _StageRoute(inputPath, program, stage)
        mutated = MutateRouteForScf(curRoute, program, atomCount)
        if mutated is None:
            return HALTED, "", "SCF escalation ladder exhausted"
        newRoute, extraBlock, label = mutated
        routeTransform = lambda r, _prog=program, _p=atomCount: (MutateRouteForScf(r, _prog, _p) or (newRoute,))[0]
        note = f"SCF failure -> {label}"
    elif diag.code == IMAG_FREQ_GATE:
        indices = diag.details.get("spuriousIndices") if diag.details.get("isTs") else diag.details.get("modeIndices")
        coords, err = DisplaceAlongImaginaryModes(output, list(indices or ()))
        if err or not coords:
            return HALTED, "", err or "could not displace coordinates along imaginary mode"
        overrideCoords = coords
        if diag.details.get("isTs") and inputPath is not None and program == Defaults.gaussianExtension:
            routeTransform = MutateRouteForTsCalcFc
        note = f"cclib displaced {len(indices or ())} small imaginary mode(s)"
    elif diag.code == OSS_COLLAPSE:
        if inputPath is None or not program:
            return HALTED, "", "missing input file for OSS collapse retry"
        curRoute = _StageRoute(inputPath, program, stage)
        mutated = MutateRouteForOss(curRoute)
        if mutated is None:
            return HALTED, "", diag.summary
        newRoute, label = mutated
        routeTransform = lambda r: (MutateRouteForOss(r) or (newRoute,))[0]
        note = f"OSS collapse -> {label}"
    else:
        return STOPPED, "", diag.summary

    submitted, problem = _SubmitReRun(
        intent, output, stage, originalStage, totalCount,
        routeTransform=routeTransform, extraOrcaBlock=extraBlock,
        overrideCoords=overrideCoords, cpus=newCpus, memoryRatio=newRatio,
        wallTime=newWall, rerunCounts=countsStr, programHint=program,
    )
    if submitted is not None:
        if intent.chain and str(intent.chain).endswith(".curse.json"):
            from .curse import MarkBranchRerunning
            MarkBranchRerunning(Path(intent.chain), job, f"{submitted.name} (ID {submitted.jobID})", Path(submitted.outputPath))
        return RERUN, f"{submitted.name} (ID {submitted.jobID})", note
    return FAILED, "", problem


def _Untracked(intent: NevaTouchIntent, output: Path) -> TrackedJob:
    """A stand-in record for a job that isn't tracked, so it is still read (its stages counted from its input) and its
    step reported."""
    program = ExtractFrom(output, ExtractProgram, output.suffix, empty="")
    inputPath = output.with_suffix(program) if program else output
    stages = ExtractFrom(inputPath, StageCount, program, empty=1) if program else 1
    return TrackedJob(intent.jobID, "", output.stem, str(output), "", program, time.time(),
                      [Stage() for _ in range(max(1, stages))], nevaTouch=intent.step, reRuns=intent.reRuns,
                      firstStage=intent.firstStage)


def _ReadChainMeta(intent: NevaTouchIntent) -> ChainStep | None:
    if not intent.chain:
        return None
    chainPath = Path(intent.chain)
    if chainPath.name.endswith(".curse.json"):
        from .curse import ReadManifest
        from .eif import ConstraintsForModRed
        manifest = ReadManifest(chainPath)
        spDict = manifest.get("spStep") or {}
        species = manifest.get("species") or {}
        if spDict:
            step = ChainStep.FromRecord(spDict)
            step.gates = not bool(species.get("noGates", False))
            step.expectedConstraints = ConstraintsForModRed(species.get("constraints", []))
            step.isTs = str(species.get("structureType", "")).upper() == "TS"
            step.expectedSpin = species.get("spin", "")
            return step
        return None
    steps, _ = ReadChain(chainPath)
    return steps[0] if steps else None


def RunStep(intent: NevaTouchIntent) -> None:
    """Takes a job's Neva-Touch Scheduler step, records what it did on the job, and sends the step's one message."""
    from .info import FileFacts
    output = Path(intent.output).resolve()
    stepBy = BY_HOOK if os.environ.get("SLURM_JOB_ID") == intent.jobID else BY_STALKER
    termination = ExtractFrom(output, ExtractTermination, -TERMINATION_TAIL, empty="")
    normal = bool(termination) and termination != Defaults.terminationVariants[2]
    job = _FindJob(intent.jobID, output, wait=stepBy == BY_HOOK)
    tracked = job is not None
    if tracked and job.cancelled:
        console.print(f"[warning]{output.name} was cancelled (cu -cancel): the Neva-Touch Scheduler takes no step."
                      f"[/warning]")
        return
    if not tracked:
        console.print(f"[warning]Job {intent.jobID} isn't tracked; its step is reported without a record.[/warning]")
        job = _Untracked(intent, output)

    ending = ReadEnding(job) if job.program else job
    if tracked and ending is not job:
        TrackJobs([ending])
    RecordEndings([ending])
    endedIn, outOfSteps = ending.stage, ending.stages[ending.stage].outOfSteps
    rerunsByKind = _ParseRerunCounts(intent.rerunCounts, intent.reRuns)
    totalReRuns = sum(rerunsByKind.values())
    console.print(f"[operation]{time.strftime('%Y-%m-%d %H:%M:%S')}: Neva-Touch Scheduler, {intent.step} step for "
                  f"{output.name} (job {intent.jobID}, by the {stepBy}): {termination or 'no termination line'}"
                  f"{f', stage {intent.firstStage + endedIn} ran out of optimizer steps' if outOfSteps else ''}."
                  f"[/operation]")

    outcome, nextJob, nextJobs, note, stepKind, stepStage, stepCount = STOPPED, "", [], "", "", 0, 0
    catLimit = max(0, int(Defaults.ntsReRunLimit))
    globalLimit = max(0, int(Defaults.ntsMaxTotalReRuns))

    def _TryRecover(diag: Diagnosis, stageIdx: int) -> None:
        nonlocal outcome, nextJob, note, stepKind, stepStage, stepCount
        stepKind = diag.category
        stepStage = intent.firstStage + endedIn
        if not diag.recoverable:
            outcome = HALTED if diag.code != "UNKNOWN_ERROR" else STOPPED
            note = diag.summary
            return
        catCount = rerunsByKind.get(diag.category, 0) + 1
        stepCount = catCount
        if catCount > catLimit or totalReRuns + 1 > globalLimit:
            outcome = GAVE_UP
            note = (f"global re-run ceiling ({globalLimit}) reached"
                    if totalReRuns + 1 > globalLimit and catCount <= catLimit else diag.summary)
            return
        nextCounts = {**rerunsByKind, diag.category: catCount}
        outcome, nextJob, note = _ExecuteRecovery(
            intent, output, job, diag, stageIdx, stepStage, nextCounts,
        )

    if intent.step == NTS_FANOUT:
        if normal and intent.chain:
            from .curse import RunFanoutStep
            outcome, nextJobs, note = RunFanoutStep(Path(intent.chain), output, ending)
            if nextJobs:
                nextJob = nextJobs[0]
        elif normal:
            outcome, note = STOPPED, "missing CURSE manifest (--chain)"
        else:
            outcome, note = STOPPED, termination or "CREST failed before conformer fan-out"
    elif intent.step == NTS_DONE:
        if normal:
            outcome = CHAIN_COMPLETE
            facts = FileFacts(output) if HasContent(output) else {}
            warnings = CollectWarnings(output, facts=facts)
            if warnings:
                note = "; ".join(w.summary for w in warnings)
                for w in warnings:
                    console.print(f"[warning]NTS diagnostic warning ({w.code}): {escape(w.summary)}[/warning]")
        else:
            diag = DiagnoseOutput(output, jobID=intent.jobID, cluster=intent.cluster or "", slurmState="" if termination else None)
            if diag and diag.recoverable and diag.code in (WALLTIME_TIMEOUT, OOM_KILL, SCF_FAILURE):
                _TryRecover(diag, endedIn + 1)
            else:
                outcome = STOPPED if (not diag or diag.code == "UNKNOWN_ERROR") else HALTED
                note = diag.summary if diag else ""
    elif outOfSteps or not normal:
        diag = DiagnoseOutput(output, jobID=intent.jobID, cluster=intent.cluster or "", slurmState="" if termination else None)
        if diag is None and outOfSteps:
            diag = Diagnosis(OUT_OF_STEPS, "error", CAT_OUT_OF_STEPS, job.program, endedIn + 1, "",
                             f"Optimization ran out of steps in stage {endedIn + 1}.", recoverable=True)
        if diag is not None:
            _TryRecover(diag, endedIn + 1)
        if intent.step == NTS_BARRIER and intent.chain and outcome in (HALTED, STOPPED, GAVE_UP, FAILED):
            from .curse import RunBarrierStep
            bState = "halted" if outcome in (HALTED, GAVE_UP) else "failed"
            RunBarrierStep(Path(intent.chain), output, ending, bState, note=note)
    elif normal:
        facts = FileFacts(output) if HasContent(output) else {}
        chainMeta = _ReadChainMeta(intent)
        warnings = CollectWarnings(output, facts=facts, expectedSpin=chainMeta.expectedSpin if chainMeta else "")
        for w in warnings:
            console.print(f"[warning]NTS diagnostic warning ({w.code}): {escape(w.summary)}[/warning]")
        ossWarn = next((w for w in warnings if w.code == OSS_COLLAPSE and w.recoverable), None)
        gatesEnabled = bool(Defaults.ntsPreSpGates) and not intent.noGates and (chainMeta.gates if chainMeta else True)
        gateIssues = (DiagnosePreSpGates(facts, expectedConstraints=chainMeta.expectedConstraints if chainMeta else None,
                                         isTs=chainMeta.isTs if chainMeta else None)
                      if gatesEnabled and facts else [])
        if ossWarn is not None:
            _TryRecover(ossWarn, endedIn + 1)
            if intent.step == NTS_BARRIER and intent.chain and outcome in (HALTED, STOPPED, GAVE_UP, FAILED):
                from .curse import RunBarrierStep
                RunBarrierStep(Path(intent.chain), output, ending, "halted", note=note)
        elif gateIssues:
            _TryRecover(gateIssues[0], endedIn + 1)
            if intent.step == NTS_BARRIER and intent.chain and outcome in (HALTED, STOPPED, GAVE_UP, FAILED):
                from .curse import RunBarrierStep
                RunBarrierStep(Path(intent.chain), output, ending, "halted", note=note)
        elif intent.step == NTS_BARRIER and intent.chain:
            from .curse import RunBarrierStep
            outcome, nextJobs, note = RunBarrierStep(Path(intent.chain), output, ending, "converged")
            if nextJobs:
                nextJob = nextJobs[0]
        else:
            submitted = _SubmitSinglePoint(intent, output)
            if submitted is not None:
                outcome, nextJob = SUBMITTED, f"{submitted.name} (ID {submitted.jobID})"
            else:
                outcome, note = FAILED, f"see {output.stem}{NTS_LOG}"

    def Record(record: TrackedJob) -> None:
        record.stepBy, record.stepOutcome, record.nextJob, record.stepNote = stepBy, outcome, nextJob, note
        record.nextJobs = list(nextJobs) if nextJobs else ([nextJob] if nextJob else [])
        record.stepKind, record.stepStage, record.stepCount = stepKind, stepStage, stepCount

    Record(job)
    if outcome == FAILED and stepBy == BY_HOOK:
        sent = False
        console.print("[warning]Nothing was submitted; the next stalker to see this job takes the step "
                      "(its message with it).[/warning]")
    else:
        message = EndingMessage(job, termination)
        sent = NotifyPersonal(message)
        console.print(f"[info]{'Sent' if sent else 'Not sent (a stalker sends it once the job leaves the queue)'}: "
                      f"{escape(message)}[/info]", highlight=False)

    def Store(record: TrackedJob) -> None:
        Record(record)
        record.notified = record.notified or sent
    UpdateTracked(job.key, Store)


def FireStep(job: TrackedJob) -> None:
    """A stalker takes a job's step its hook didn't (stalk._FireFallbacks, once claimed): the hook's own command, as a
    run of its own in the job's folder, its output added to the job's log. If that run couldn't record anything (the
    folder is gone, it crashed), the failure is recorded here, for the stalker's message."""
    folder, log, problem = Path(job.outputPath).parent, job.logPath, ""
    if not folder.is_dir():
        problem = f"its folder {folder} is gone"
    elif not Path(job.outputPath).is_file():
        problem = f"its output {Path(job.outputPath).name} is gone"
    else:
        try:
            with open(log, "a", encoding="utf-8") as logFile:
                logFile.write(f"\n# {time.strftime('%Y-%m-%d %H:%M:%S')}: taken by a stalker (the hook submitted "
                              f"nothing)\n")
                logFile.flush()
                result = subprocess.run(job.hookCommand, cwd=folder, stdin=subprocess.DEVNULL, stdout=logFile,
                                        stderr=subprocess.STDOUT, timeout=FIRE_TIMEOUT)
            if result.returncode != 0:
                problem = f"the step stopped with an error (see {log.name})"
        except subprocess.TimeoutExpired:
            problem = f"the step took over {FIRE_TIMEOUT // 60} minutes (see {log.name})"
        except OSError as error:
            problem = str(error)
    if not problem:
        return

    def Failed(record: TrackedJob) -> None:
        # Only if the step itself recorded nothing
        if record.stepBy != BY_STALKER:
            record.stepBy, record.stepOutcome, record.stepNote = BY_STALKER, FAILED, problem
    UpdateTracked(job.key, Failed)
