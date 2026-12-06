"""CompUtils Reaction Sequence Engine (`CURSE`) & DAG barrier coordinator.

Compiles species pipelines (Intermediate vs. TS; closed-shell CSS vs. open-shell OSS/OPEN) across
CREST -> Opt/ModRed/Stab/OptTS -> Dedupe Barrier -> Gaussian/ORCA SP, managing atomic `<base>.curse.json`
manifests under `FileLock`. Never auto-runs GoodVibes (stops cleanly after SPs for human/agent review).
"""
from contextlib import contextmanager
from pathlib import Path
import json
import os

import regex

from . import agent
from .actions  import NTS_BARRIER, NTS_DONE, NTS_FANOUT, NTS_SP, SpinState
from .catalog  import STAGE_JOIN, STAGE_SPLIT, ParseRouteTemplate
from .console  import console
from .dedupe   import DeduplicateConformers, ExtractLastCoordsFromOut
from .defaults import Defaults
from .eif      import (ConstraintsForCrest, ConstraintsForModRed, ExtendedInputEntry, FromCrest,
                       ResolveEntryMethod, WriteEif)
from .fileops  import FileLock, HasContent, MapFile, extensionGetter, fileCreation
from .intent   import SinglePointIntent
from .molecule import Molecule
from .notify   import NotifyPersonal
from .stalk    import (AWAITING_BARRIER, DEDUPED, FAILED, HALTED, STOPPED, SUBMITTED, TrackedJob, UpdateTracked)

CURSE_SUFFIX = ".curse.json"
CURSE_VERSION = 1
ORCA_STAB_BLOCK = "%scf\n  STABPerform true\n  STABRestartUHFifUnstable true\nend"
BRANCH_TERMINAL = frozenset({"converged", "halted", "cancelled", "failed"})

_BRACKET_GROUP_RE = regex.compile(r"\[([^:\]]+):([^\]]*)\]")
_STAGE_SPLIT_RE = regex.compile(STAGE_SPLIT)
_TAG_RE = regex.compile(r"\{[^{}]+\}")
_OPT_KW_RE = regex.compile(r"(?i)(?:^|(?<=\s))opt(?:=\([^)]*\)|=[^\s]+)?(?=\s|$)")
_FREQ_KW_RE = regex.compile(r"(?i)(?:^|(?<=\s))freq(?:=\([^)]*\)|=[^\s]+)?(?=\s|$)")
_STABLE_KW_RE = regex.compile(r"(?i)(?:^|(?<=\s))stable(?:=\([^)]*\)|=[^\s]+)?(?=\s|$)")
_GEOM_GUESS_KW_RE = regex.compile(r"(?i)(?:^|(?<=\s))(?:geom|guess|chkbasis|chkbas)(?:=\([^)]*\)|=[^\s]+)?(?=\s|$)")
_GUESS_MIX_KW_RE = regex.compile(r"(?i)(?:^|(?<=\s))guess(?:=\([^)]*\bmix\b[^)]*\)|=mix)(?=\s|$)")
_ORCA_SCF_BLOCK_RE = regex.compile(r"(?is)(%scf\b.*?)(?=\bend\b)")
_SCF_ENERGY_RE = regex.compile(rb"SCF Done:\s+E\([^)]+\)\s*=\s*(-?\d+\.\d+)")
_ORCA_ENERGY_RE = regex.compile(rb"FINAL SINGLE POINT ENERGY\s+(-?\d+\.\d+)")


# ─── Spin & Route Compilation ─────────────────────────────────────────────────

def IsOpenShell(spin: SpinState | str, multiplicity: int) -> bool:
    """True when species requires unrestricted/open-shell handling (OSS singlet or multiplicity > 1)."""
    spinVal = spin.value if isinstance(spin, SpinState) else str(spin or "").strip().lower()
    return int(multiplicity or 1) > 1 or spinVal in (SpinState.OSS.value, SpinState.OPEN.value)


def _IsOss(spin: SpinState | str, multiplicity: int) -> bool:
    spinVal = spin.value if isinstance(spin, SpinState) else str(spin or "").strip().lower()
    return int(multiplicity or 1) == 1 and spinVal == SpinState.OSS.value


def _CleanStageBody(text: str, *, dropOpt: bool = False, dropFreq: bool = False,
                    dropStable: bool = False, dropGeomGuess: bool = False) -> str:
    patterns = []
    if dropOpt:
        patterns.append(_OPT_KW_RE)
    if dropFreq:
        patterns.append(_FREQ_KW_RE)
    if dropStable:
        patterns.append(_STABLE_KW_RE)
    if dropGeomGuess:
        patterns.append(_GEOM_GUESS_KW_RE)

    def _strip(segment: str) -> str:
        cur = segment
        for pat in patterns:
            cur = pat.sub("", cur)
        return " ".join(cur.split())

    def _replaceBracket(match) -> str:
        sel, body = match.group(1), match.group(2)
        cleaned = _strip(body)
        return f"[{sel}: {cleaned}]" if cleaned else ""

    out = _BRACKET_GROUP_RE.sub(_replaceBracket, text)
    return _strip(out)


def _ExtractMethodAndTags(stageText: str, includeOssMix: bool = False) -> str:
    """Keep full functional/basis, solvation, dispersion, {tags}, and [groups] for a `Stable=Opt` Gaussian stage."""
    clean = _CleanStageBody(stageText, dropOpt=True, dropFreq=True, dropStable=True, dropGeomGuess=True)
    parts = [clean or "UB3LYP/6-31G(d)", "stable=opt"]
    if includeOssMix:
        parts.append("guess=mix")
    return " ".join(p for p in parts if p)


def CompileOptRoute(baseRoute: str, structureType: str, spin: SpinState | str, multiplicity: int,
                    constraints: list[str] | None = None, tsHessian: str | None = None) -> tuple[str, list[str]]:
    """Compile Stage 2 optimization route for any of the 4 canonical RSE tracks.

    Returns `(compiledRoute, modRedConstraintLines)`.
    - Intermediate (CSS/Open-Shell): `Opt + Freq` (preserving method, tags, and [groups]).
    - TS Closed-Shell (with constraints): `ModRed+Freq -> OptTS+Freq` (`readfc` or `calcfc`).
    - TS Open-Shell (with constraints): `ModRed+Freq -> Stable=Opt -> OptTS+Freq` (always enforces `calcfc`!).
    """
    stage1 = _STAGE_SPLIT_RE.split((baseRoute or "").strip())[0].strip()
    isTs = str(structureType or "").strip().upper() == "TS"
    openShell = IsOpenShell(spin, multiplicity)
    oss = _IsOss(spin, multiplicity)
    modred = ConstraintsForModRed(constraints or [])

    if not isTs:
        body = stage1
        extra = []
        if _OPT_KW_RE.search(_BRACKET_GROUP_RE.sub(" ", body)) is None:
            extra.append("opt")
        if _FREQ_KW_RE.search(_BRACKET_GROUP_RE.sub(" ", body)) is None:
            extra.append("freq")
        compiled = f"{body} {' '.join(extra)}".strip() if extra else body
        return compiled, []

    freqMatch = _FREQ_KW_RE.search(_BRACKET_GROUP_RE.sub(" ", stage1))
    freqKw = freqMatch.group(0).strip() if freqMatch else "freq"
    core = _CleanStageBody(stage1, dropOpt=True, dropFreq=True, dropStable=True)
    if modred:
        modredStage = f"{core} opt=modredundant {freqKw}".strip()
        if openShell:
            # Wavefunction relaxation in middle Stab invalidates ModRed Hessian -> always enforce calcfc
            stabStage = _ExtractMethodAndTags(core, includeOssMix=oss)
            opttsStage = f"{core} opt=(ts,calcfc,noeigen,nofreeze) {freqKw}".strip()
            return f"{modredStage}{STAGE_JOIN}{stabStage}{STAGE_JOIN}{opttsStage}", modred
        hess = (tsHessian or Defaults.curseTsHessian or "readfc").strip().lower()
        if hess not in ("readfc", "calcfc"):
            hess = "readfc"
        opttsStage = f"{core} opt=(ts,{hess},noeigen,nofreeze) {freqKw}".strip()
        return f"{modredStage}{STAGE_JOIN}{opttsStage}", modred

    # Unconstrained TS
    if openShell:
        stabStage = _ExtractMethodAndTags(core, includeOssMix=oss)
        opttsStage = f"{core} opt=(ts,calcfc,noeigen) {freqKw}".strip()
        return f"{stabStage}{STAGE_JOIN}{opttsStage}", []
    return f"{core} opt=(ts,calcfc,noeigen) {freqKw}".strip(), []


def CompileSpRoute(baseSpRoute: str, spin: SpinState | str, multiplicity: int,
                   nbo: bool = False) -> tuple[str, list[str]]:
    """Compile Single Point route and ORCA stability blocks for closed-shell or open-shell species."""
    cleanRoute = (baseSpRoute or "").strip()
    stage1 = _STAGE_SPLIT_RE.split(cleanRoute)[0].strip()
    tpl = ParseRouteTemplate(stage1)
    ext = extensionGetter(tpl.method)

    if not IsOpenShell(spin, multiplicity):
        return cleanRoute, []

    if ext == Defaults.orcaExtension:
        return stage1, [ORCA_STAB_BLOCK]

    # Gaussian Open-Shell SP: single-stage Stable=Opt (+ guess=mix for OSS); add 2nd link only when -nbo needs read
    body = _CleanStageBody(stage1, dropOpt=True, dropFreq=True, dropStable=True)
    oss = _IsOss(spin, multiplicity)
    if oss and _GUESS_MIX_KW_RE.search(body) is None:
        body = f"{body} guess=mix".strip()
    if _STABLE_KW_RE.search(_BRACKET_GROUP_RE.sub(" ", body)) is None:
        body = f"{body} stable=opt".strip()
    if nbo:
        tags = " ".join(_TAG_RE.findall(stage1))
        second = " ".join(p for p in (_MethodOnly(stage1), "geom=allcheck", "guess=read", "ChkBasis", tags) if p)
        return f"{body}{STAGE_JOIN}{second}", []
    return body, []


def _MethodOnly(stageText: str) -> str:
    stripped = _TAG_RE.sub(" ", _BRACKET_GROUP_RE.sub(" ", stageText))
    for tok in stripped.split():
        if "/" in tok:
            return tok.split("/")[0]
    return stripped.split()[0] if stripped.split() else "M06"


def ApplyOpenShellSpStability(baseSpRoute: str, existingBlocks: list[str], spin: SpinState | str,
                              multiplicity: int, nbo: bool = False) -> tuple[str, list[str]]:
    """Ensure SP route/blocks include open-shell stability if classified open-shell upfront or at runtime."""
    if not IsOpenShell(spin, multiplicity):
        return baseSpRoute, list(existingBlocks)
    route, neededBlocks = CompileSpRoute(baseSpRoute, spin, multiplicity, nbo=nbo)
    merged = list(existingBlocks)
    for blk in neededBlocks:
        if blk not in merged:
            merged.append(blk)
    return route, merged


def InjectOrcaStabInText(inpText: str) -> str:
    """Inject ORCA SCF stability directives into a rendered ORCA `.inp` string without duplicating `%scf`."""
    if "stabperform" in inpText.lower():
        return inpText
    m = _ORCA_SCF_BLOCK_RE.search(inpText)
    if m is not None:
        body = m.group(1).rstrip()
        patched = f"{body}\n  STABPerform true\n  STABRestartUHFifUnstable true\n"
        return inpText[:m.start()] + patched + inpText[m.end():]
    marker = "* xyz"
    pos = inpText.lower().find(marker)
    if pos >= 0:
        return inpText[:pos] + ORCA_STAB_BLOCK + "\n\n" + inpText[pos:]
    return inpText.rstrip() + "\n" + ORCA_STAB_BLOCK + "\n"


# ─── Atomic `<base>.curse.json` Manifest & Locking ────────────────────────────

def ManifestPath(baseName: str, folder: Path | None = None) -> Path:
    return (Path(folder) if folder else Path.cwd()) / f"{baseName}{CURSE_SUFFIX}"


@contextmanager
def _ManifestLock(path: Path):
    lock = FileLock(Path(path).with_name(Path(path).name + ".lock"))
    with lock:
        yield


def ReadManifest(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}


def WriteManifestAtomic(path: Path, manifest: dict) -> None:
    dest = Path(path)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, dest)


def ClaimBarrierIfReady(manifestPath: Path) -> tuple[bool, dict]:
    """Under FileLock, claim the dedup barrier iff every branch is terminal and barrierClaimed is False."""
    path = Path(manifestPath)
    with _ManifestLock(path):
        manifest = ReadManifest(path)
        branches = manifest.get("branches") or {}
        if not manifest or manifest.get("barrierClaimed") or not branches:
            return False, manifest
        if not all(b.get("state") in BRANCH_TERMINAL for b in branches.values()):
            return False, manifest
        manifest["barrierClaimed"] = True
        WriteManifestAtomic(path, manifest)
        return True, manifest


def ExtractScfEnergyHartree(outputPath: Path) -> float | None:
    """Fast mmap extraction of final SCF energy (Hartree) from Gaussian or ORCA output."""
    p = Path(outputPath)
    if not HasContent(p):
        return None
    with MapFile(p) as data:
        tailStart = max(0, len(data) - 1024 * 1024)
        chunk = data[tailStart:]
        gMatches = list(_SCF_ENERGY_RE.finditer(chunk))
        if gMatches:
            return float(gMatches[-1].group(1))
        oMatches = list(_ORCA_ENERGY_RE.finditer(chunk))
        if oMatches:
            return float(oMatches[-1].group(1))
    return None


def _FindBranchSlot(manifest: dict, job: TrackedJob | None, outputPath: Path | None = None) -> str | None:
    branches = manifest.get("branches") or {}
    if job is not None:
        for slot, rec in branches.items():
            if (rec.get("jobId") and rec.get("jobId") == job.jobID) or rec.get("jobName") == job.name:
                return slot
            if rec.get("trackedKey") and rec.get("trackedKey") == job.key:
                return slot
    if outputPath is not None:
        outName = Path(outputPath).name
        outRes = str(Path(outputPath).resolve())
        for slot, rec in branches.items():
            rp = rec.get("outputPath", "")
            if rp and (Path(rp).name == outName or rp == outRes):
                return slot
    return None


def MarkBranchRerunning(manifestPath: Path, oldJob: TrackedJob, newJobLabel: str, newOutputPath: Path) -> None:
    """Keep a restarted branch non-terminal (`rerunning`) inside `<base>.curse.json` so barrier waits cleanly."""
    path = Path(manifestPath)
    if not path.is_file():
        return
    with _ManifestLock(path):
        manifest = ReadManifest(path)
        slot = _FindBranchSlot(manifest, oldJob, Path(oldJob.outputPath))
        if slot is None:
            return
        branch = manifest["branches"][slot]
        branch["state"] = "rerunning"
        branch["outputPath"] = str(Path(newOutputPath).resolve())
        # Parse `<name> (ID <id>)` when present
        if " (ID " in newJobLabel and newJobLabel.endswith(")"):
            jName, _, jId = newJobLabel[:-1].partition(" (ID ")
            branch["jobName"] = jName
            branch["jobId"] = jId
        branch["note"] = f"re-running as {newJobLabel}"
        WriteManifestAtomic(path, manifest)


# ─── Branch Opt & SP Submission Helpers ───────────────────────────────────────

def _OptMethodRoute(methodName: str, structureType: str) -> tuple[str, str]:
    """Resolve an Optimization Method route line `(chosenName, routeText)` by explicit name or defaults."""
    from .jobs import OptMethods
    methods = OptMethods()
    if not methods:
        raise agent.UsageError("No Optimization Methods configured in keylists.cusf.")
    if methodName:
        wanted = methodName.strip().lower()
        for key, route in methods.items():
            if key.lower() == wanted:
                return key, route
        raise agent.UsageError(f"Unknown Optimization Method '{methodName}'. Active: {', '.join(methods)} (cu -methods).")
    # Default heuristic: match TS suffix/tag when TS, else first method
    if str(structureType).upper() == "TS":
        for key, route in methods.items():
            if "ts" in key.lower() or "ts" in route.lower():
                return key, route
    firstName, firstRoute = next(iter(methods.items()))
    return firstName, firstRoute


def _ResolveSpPlan(spMethod: str = "", spRoute: str = "") -> tuple[str, str]:
    from .optimize import CustomMethod, SinglePointChoices
    if spRoute:
        tpl, _, prob = CustomMethod(spRoute)
        if tpl is None:
            raise agent.UsageError(f"--sp-route: {prob}.")
        return "Custom", spRoute
    choices = SinglePointChoices()
    if not choices:
        raise agent.UsageError("No Single Point Methods configured (or pass --sp-route).")
    if spMethod:
        wanted = spMethod.strip().lower()
        hit = next((v for v in choices.values() if v[0].lower() == wanted), None)
        if hit is None:
            raise agent.UsageError(f"Unknown Single Point Method '{spMethod}'. Here: "
                                   f"{', '.join(v[0] for v in choices.values())} (cu -methods).")
        return hit[0], hit[3]
    first = next(iter(choices.values()))
    return first[0], first[3]


def _CrestMethodOptions(crestMethod: str = "") -> tuple[str, str]:
    from .crest import CUSTOM, Methods
    methods = Methods()
    if crestMethod:
        wanted = crestMethod.strip().lower()
        for key, opts in methods.items():
            if key.lower() == wanted:
                return key, opts
        raise agent.UsageError(f"Unknown Conformer Search Method '{crestMethod}' (check cu -methods).")
    if methods:
        key, opts = next(iter(methods.items()))
        return key, opts
    return CUSTOM, "--gfn2 --ewin 8"


def _MoleculeFromEntry(entry: ExtendedInputEntry, rdkitConformers: int | None = None,
                       rdkitConformer: int | None = None) -> tuple[Molecule, list[str]]:
    """Build a standalone `Molecule` from an `ExtendedInputEntry` (coordinates or SMILES)."""
    coords = list(entry.coordinates or [])
    charge = entry.charge
    mult = entry.multiplicity
    warnings: list[str] = []
    if not coords and entry.smiles:
        from . import smiles as smilesMod
        chosenMol, build, problem = smilesMod.SmilesMolecule(
            entry.smiles, entry.name, rdkitConformers, int(rdkitConformer or 1),
        )
        if chosenMol is None:
            raise agent.UsageError(f"--smiles ({entry.name}): {problem}")
        if build is not None:
            warnings.extend(build.warnings)
        coords = list(chosenMol.coordinateList)
        if charge is None:
            charge = int(chosenMol.charge)
        if mult is None:
            mult = int(chosenMol.multiplicity)
    charge = 0 if charge is None else int(charge)
    mult = 1 if mult is None else int(mult)
    spin = _ResolveSpinEnum(entry.spin, mult)
    mol = Molecule(Path(""), entry.name, charge, mult, coords, "", entry.name, spinState=spin)
    return mol, warnings


def _ResolveSpinEnum(spinText: str, multiplicity: int) -> SpinState:
    if int(multiplicity or 1) > 1:
        return SpinState.OPEN
    low = (spinText or "").strip().lower()
    if low == SpinState.OSS.value:
        return SpinState.OSS
    if low == SpinState.OPEN.value:
        return SpinState.OPEN
    return SpinState.CSS


def _BuildBranchChainStep(spPlan: dict, optSpin: SpinState, multiplicity: int) -> dict:
    route, blocks = ApplyOpenShellSpStability(
        spPlan.get("route", ""), spPlan.get("blocks", []), optSpin, multiplicity, nbo=bool(spPlan.get("nbo"))
    )
    step = dict(spPlan)
    step["route"] = route
    step["blocks"] = blocks
    return step


def _SubmitSingleSpFromBranch(branchRec: dict, spPlan: dict, *, cpus: int | None = None,
                              memoryRatio: float | None = None, wallTime: str | None = None,
                              partition: str | None = None, cluster: str | None = None,
                              folder: Path | None = None) -> tuple[TrackedJob | None, str]:
    from .dispatch import Dispatch, _LoadMolecule
    outPath = Path(branchRec["outputPath"])
    if not outPath.is_file():
        return None, f"missing opt output {outPath.name}"
    mol = _LoadMolecule(outPath)
    effSpin = mol.spinState if mol is not None else SpinState.CSS
    effMult = int(mol.multiplicity or 1) if mol is not None else 1
    spRoute, blocks = ApplyOpenShellSpStability(
        spPlan.get("route", ""), spPlan.get("blocks", []), effSpin, effMult, nbo=bool(spPlan.get("nbo"))
    )
    spIntent = SinglePointIntent(
        files=[outPath],
        nevaTouch=NTS_DONE,
        route=spRoute,
        cpus=spPlan.get("cpus") or cpus,
        memoryRatio=spPlan.get("memoryRatio") if spPlan.get("memoryRatio") is not None else memoryRatio,
        wallTime=spPlan.get("wallTime") or wallTime,
        partition=spPlan.get("partition") or partition,
        cluster=spPlan.get("cluster") or cluster,
        nbo7=bool(spPlan.get("nbo")),
        checkpoint=bool(spPlan.get("checkpoint")),
        blocks=blocks,
    )
    prevCwd = Path.cwd()
    try:
        if folder and Path(folder) != prevCwd:
            os.chdir(folder)
        submitted = Dispatch(spIntent)
    finally:
        if Path.cwd() != prevCwd:
            os.chdir(prevCwd)
    if not submitted:
        return None, f"SP dispatch skipped for {outPath.name}"
    return submitted[0], f"{submitted[0].name} (ID {submitted[0].jobID})"


def _SubmitOptBranch(entry: ExtendedInputEntry, manifestPath: Path, manifest: dict,
                     stepMode: str, dryRunPreview: bool = False) -> tuple[TrackedJob | None, dict, str]:
    """Compile and submit (or preview) one conformer OptimizationJob (supports Gaussian multi-stage & ModRed)."""
    from .optimize import OptimizationJob, SinglePointStep
    from .jobs import runJob
    from .intent import RunIntent
    from .nevatouch import ChainPath, WriteChain

    species = manifest["species"]
    optPlan = manifest["optPlan"]
    spPlan = manifest["spStep"]

    mol, _ = _MoleculeFromEntry(entry)
    spin = _ResolveSpinEnum(entry.spin or species.get("spin", ""), mol.multiplicity)
    compiledRoute, modredLines = CompileOptRoute(
        optPlan["baseRoute"],
        entry.structureType or species["structureType"],
        spin,
        mol.multiplicity,
        entry.constraints or species.get("constraints", []),
        tsHessian=species.get("tsHessian"),
    )
    tpl = ParseRouteTemplate(compiledRoute)
    ext = extensionGetter(tpl.method)

    optCpus = int(optPlan.get("cpus") or Defaults.CPU)
    optMem = optPlan.get("memoryRatio")
    spStepDict = _BuildBranchChainStep(spPlan, spin, mol.multiplicity)

    thenStep = SinglePointStep(
        name=spStepDict.get("name", "SP"),
        route=spStepDict.get("route", ""),
        cpus=int(spStepDict.get("cpus") or Defaults.CPU),
        memory=spStepDict.get("memoryRatio"),
        wallTime=spStepDict.get("wallTime"),
        partition=spStepDict.get("partition"),
        cluster=spStepDict.get("cluster"),
        nbo=bool(spStepDict.get("nbo")),
        checkpoint=bool(spStepDict.get("checkpoint")),
        explicitCpus=bool(spStepDict.get("explicitCpus")),
    )
    stageInputs = {1: "\n".join(modredLines)} if modredLines else {}
    job = OptimizationJob(
        molecule=mol,
        name=entry.name,
        charge=mol.charge,
        multiplicity=mol.multiplicity,
        spin=spin,
        template=tpl,
        extension=ext,
        cpus=optCpus,
        memory=optMem,
        stageInputs=stageInputs,
        then=thenStep,
        wallTime=optPlan.get("wallTime"),
        partition=optPlan.get("partition"),
        cluster=optPlan.get("cluster"),
        explicitCpus=bool(optPlan.get("explicitCpus")),
    )
    job.Apply()
    errors, _, fileProblem = job.Check()
    if errors or fileProblem:
        reason = "; ".join([*errors, *( [fileProblem] if fileProblem else [] )])
        agent.Skip(entry.name, reason)
        return None, {}, reason

    preview = {
        "name": entry.name,
        "charge": mol.charge,
        "multiplicity": mol.multiplicity,
        "spin": spin.value,
        "structureType": entry.structureType,
        "optRoute": compiledRoute,
        "modredLines": modredLines,
        "spRoute": spStepDict.get("route", ""),
        "spBlocks": spStepDict.get("blocks", []),
        "nevaTouch": stepMode,
    }
    if dryRunPreview:
        return None, preview, ""

    folder = Path(manifestPath).parent
    inputPath = (folder / fileCreation(job.name, job.extension)).resolve()
    chainTarget = str(Path(manifestPath).resolve()) if stepMode == NTS_BARRIER else str(ChainPath(inputPath).resolve())
    optIntent = RunIntent(
        files=[inputPath],
        cpus=optCpus,
        memoryRatio=optMem,
        slurmMem=optPlan.get("slurmMem"),
        nextCpus=thenStep.cpus,
        nextMemoryRatio=thenStep.memory,
        wallTime=optPlan.get("wallTime"),
        partition=optPlan.get("partition"),
        cluster=optPlan.get("cluster"),
        nevaTouch=stepMode,
        chain=chainTarget,
        noGates=bool(species.get("noGates")),
    )
    if stepMode == NTS_SP:
        job.WriteChain(
            inputPath,
            gates=not bool(species.get("noGates")),
            expectedConstraints=modredLines,
            isTs=(str(entry.structureType).upper() == "TS"),
            expectedSpin=spin.value,
        )
        # Keep compiled ORCA blocks inside ChainStep written to .chain.json
        if spStepDict.get("blocks"):
            from .nevatouch import ReadChain
            cSteps, _ = ReadChain(ChainPath(inputPath))
            if cSteps:
                cSteps[0].blocks = list(spStepDict["blocks"])
                WriteChain(ChainPath(inputPath), cSteps)

    job.molecule.template = tpl
    job.molecule.extensionType = ext
    job.molecule.fullPath = inputPath
    # job.InputText() renders JobInputText with ModRed extraInput & multi-stage checkpoints cleanly
    inputText = job.InputText()
    inputPath.write_text(inputText, encoding="utf-8", newline="\n")
    agent.Written(inputPath)

    tracked: list[TrackedJob] = []
    prevCwd = Path.cwd()
    try:
        if folder != prevCwd:
            os.chdir(folder)
        runJob(job.molecule, optIntent, tracked)
    finally:
        if Path.cwd() != prevCwd:
            os.chdir(prevCwd)
    if not tracked:
        return None, preview, ""
    return tracked[0], preview, ""


# ─── DAG Transitions: NTS_FANOUT & NTS_BARRIER ────────────────────────────────

def RunFanoutStep(manifestPath: Path, crestOutput: Path,
                  crestJob: TrackedJob | None = None) -> tuple[str, list[str], str]:
    """Fan out a finished CREST search into N compiled Opt jobs (`NTS_BARRIER` or fast-path `NTS_SP`)."""
    path = Path(manifestPath)
    manifest = ReadManifest(path)
    if not manifest:
        return FAILED, [], f"CURSE manifest {path.name} cannot be read"

    species = manifest["species"]
    folder = path.parent
    entries, problems = FromCrest(
        Path(crestOutput),
        top=species.get("top"),
        ewin=species.get("ewin"),
        baseName=manifest["baseName"],
        structureType=species.get("structureType", "Intermediate"),
        spin=species.get("spin", ""),
        method=manifest["optPlan"].get("methodName", ""),
        charge=species.get("charge"),
        multiplicity=species.get("multiplicity"),
        includeConstraints=True,
    )
    if problems or not entries:
        return HALTED, [], "; ".join(problems) if problems else "CREST produced 0 conformers"

    confEifPath = folder / f"{manifest['baseName']}_conformers{Defaults.extendedInputExtension}"
    WriteEif(entries, confEifPath, headerComment=f"CURSE fan-out conformers from {Path(crestOutput).name}")

    useBarrier = bool(species.get("dedupe", True)) and len(entries) > 1
    stepMode = NTS_BARRIER if useBarrier else NTS_SP

    # Pre-populate all branch slots BEFORE submitting so early finishes cannot see a partial barrier
    branches: dict[str, dict] = {
        entry.name: {
            "jobName": entry.name,
            "jobId": "",
            "cluster": "",
            "trackedKey": "",
            "outputPath": str((folder / fileCreation(entry.name, Defaults.outputExtension)).resolve()),
            "state": "pending",
            "energyHartree": None,
            "duplicateOf": "",
            "deltaEKcal": None,
            "rmsd": None,
            "spJob": "",
            "note": "",
        }
        for entry in entries
    }
    with _ManifestLock(path):
        latest = ReadManifest(path) or manifest
        latest["branches"] = branches
        WriteManifestAtomic(path, latest)

    nextLabels: list[str] = []
    for entry in entries:
        # Preserve species-level constraints when CREST output didn't echo them
        if not entry.constraints and species.get("constraints"):
            entry.constraints = list(species["constraints"])
        tracked, _, err = _SubmitOptBranch(entry, path, manifest, stepMode, dryRunPreview=False)
        if tracked is not None:
            label = f"{tracked.name} (ID {tracked.jobID})"
            nextLabels.append(label)
            updateRec = {
                "jobName": tracked.name,
                "jobId": tracked.jobID,
                "cluster": tracked.cluster,
                "trackedKey": tracked.key,
                "outputPath": str(Path(tracked.outputPath).resolve()),
                "state": "running",
            }
        else:
            updateRec = {"state": "failed", "note": err or "submission failed"}
        with _ManifestLock(path):
            latest = ReadManifest(path) or manifest
            cur = latest.setdefault("branches", {}).setdefault(entry.name, {})
            cur.update(updateRec)
            WriteManifestAtomic(path, latest)

    if not nextLabels:
        return FAILED, [], "no conformer optimizations could be submitted"
    return SUBMITTED, nextLabels, f"fan-out submitted {len(nextLabels)} conformer Opt(s)"


def _ProcessClaimedBarrier(manifestPath: Path, manifest: dict) -> tuple[dict[str, str], dict[str, tuple[str, str]], str]:
    """Run deduplication and submit M <= N unique SPs across a newly claimed `<base>.curse.json` manifest."""
    branches = manifest.get("branches") or {}
    species = manifest.get("species") or {}
    spPlan = manifest.get("spStep") or {}
    folder = Path(manifestPath).parent

    candidates: list[dict] = []
    haltedCount = 0
    failedCount = 0
    for slot, rec in branches.items():
        st = rec.get("state")
        if st == "converged":
            outP = Path(rec["outputPath"])
            energy = rec.get("energyHartree")
            if energy is None:
                energy = ExtractScfEnergyHartree(outP)
            syms, coords = ExtractLastCoordsFromOut(outP)
            if energy is not None and syms and coords:
                candidates.append({
                    "name": slot,
                    "outputPath": str(outP),
                    "energyHartree": float(energy),
                    "symbols": syms,
                    "coords": coords,
                })
        elif st == "halted":
            haltedCount += 1
        elif st in ("failed", "cancelled"):
            failedCount += 1

    uniqueList, dupList = DeduplicateConformers(candidates) if candidates else ([], [])
    dupMap = {d["name"]: d for d in dupList}
    spOutcomes: dict[str, tuple[str, str]] = {}

    for dup in dupList:
        slot = dup["name"]
        msg = f"Duplicate of {dup['duplicateOf']} (dE={dup['deltaEKcal']:.2f} kcal/mol, RMSD={dup['rmsd']:.3f} A)"
        rec = branches[slot]
        rec["duplicateOf"] = dup["duplicateOf"]
        rec["deltaEKcal"] = dup["deltaEKcal"]
        rec["rmsd"] = dup["rmsd"]
        rec["note"] = msg
        spOutcomes[slot] = (DEDUPED, msg)
        if rec.get("trackedKey"):
            UpdateTracked(rec["trackedKey"], lambda r, _m=msg: (
                setattr(r, "stepOutcome", DEDUPED),
                setattr(r, "stepNote", _m),
                None,
            )[-1])

    submittedLabels: list[str] = []
    for uniq in uniqueList:
        slot = uniq["name"]
        rec = branches[slot]
        spJob, label = _SubmitSingleSpFromBranch(rec, spPlan, folder=folder)
        if spJob is not None:
            rec["spJob"] = label
            submittedLabels.append(label)
            spOutcomes[slot] = (SUBMITTED, label)
            if rec.get("trackedKey"):
                UpdateTracked(rec["trackedKey"], lambda r, _lbl=label: (
                    setattr(r, "stepOutcome", SUBMITTED),
                    setattr(r, "nextJob", _lbl),
                    setattr(r, "nextJobs", [_lbl]),
                    setattr(r, "stepNote", ""),
                    None,
                )[-1])
        else:
            rec["note"] = label
            spOutcomes[slot] = (FAILED, label)
            if rec.get("trackedKey"):
                UpdateTracked(rec["trackedKey"], lambda r, _lbl=label: (
                    setattr(r, "stepOutcome", FAILED),
                    setattr(r, "stepNote", _lbl),
                    None,
                )[-1])

    with _ManifestLock(manifestPath):
        latest = ReadManifest(manifestPath) or manifest
        for slot, rec in branches.items():
            if slot in latest.get("branches", {}):
                latest["branches"][slot].update(rec)
        latest["barrierClaimed"] = True
        WriteManifestAtomic(manifestPath, latest)

    summary = (
        f"CURSE barrier ({manifest['baseName']}): {len(branches)} Opts -> "
        f"{len(submittedLabels)} unique SP(s) submitted, {len(dupMap)} deduped, "
        f"{haltedCount} halted, {failedCount} failed/cancelled."
    )
    NotifyPersonal(summary)
    console.print(f"[good]{summary}[/good]")
    return {d["name"]: d["duplicateOf"] for d in dupList}, spOutcomes, summary


def RunBarrierStep(manifestPath: Path, optOutput: Path, job: TrackedJob | None,
                   branchState: str, note: str = "",
                   energyHartree: float | None = None) -> tuple[str, list[str], str]:
    """Record terminal Opt result under lock; claim and run deduplication barrier when last sibling completes."""
    path = Path(manifestPath)
    if not path.is_file():
        return FAILED, [], f"CURSE manifest {path.name} not found"

    effEnergy = energyHartree
    if branchState == "converged" and effEnergy is None:
        effEnergy = ExtractScfEnergyHartree(Path(optOutput))
        if effEnergy is None:
            branchState = "halted"
            note = note or f"could not read SCF energy from {Path(optOutput).name}"

    slotName = ""
    with _ManifestLock(path):
        manifest = ReadManifest(path)
        slot = _FindBranchSlot(manifest, job, Path(optOutput))
        if slot is None:
            return FAILED, [], f"job {Path(optOutput).stem} is not registered in {path.name}"
        slotName = slot
        rec = manifest["branches"][slot]
        rec["state"] = branchState
        rec["outputPath"] = str(Path(optOutput).resolve())
        if effEnergy is not None:
            rec["energyHartree"] = effEnergy
        if note:
            rec["note"] = note
        WriteManifestAtomic(path, manifest)

    claimed, fullManifest = ClaimBarrierIfReady(path)
    if not claimed:
        branches = (fullManifest or {}).get("branches") or {}
        doneN = sum(1 for b in branches.values() if b.get("state") in BRANCH_TERMINAL)
        if branchState == "converged":
            return AWAITING_BARRIER, [], f"{doneN}/{len(branches)} conformers finished"
        return (HALTED if branchState == "halted" else STOPPED), [], note

    _, spOutcomes, summary = _ProcessClaimedBarrier(path, fullManifest)
    myOutcome, myDetail = spOutcomes.get(slotName, (HALTED if branchState == "halted" else STOPPED, note))
    if myOutcome == SUBMITTED:
        return SUBMITTED, [myDetail], myDetail
    if myOutcome == DEDUPED:
        return DEDUPED, [], myDetail
    return myOutcome, [], note or summary


def NotifyCancelledJobs(cancelledJobs: list[TrackedJob]) -> None:
    """Release any `<base>.curse.json` barrier if a cancelled Opt job was the last non-terminal sibling."""
    touched: set[Path] = set()
    for job in cancelledJobs:
        if job.nevaTouch not in (NTS_BARRIER, NTS_FANOUT):
            continue
        chainArg = ""
        words = job.hookCommand or []
        for idx, word in enumerate(words[:-1]):
            if word == "--chain":
                chainArg = words[idx + 1]
                break
        if not chainArg or not chainArg.endswith(CURSE_SUFFIX):
            continue
        mPath = Path(chainArg)
        if not mPath.is_file():
            continue
        with _ManifestLock(mPath):
            manifest = ReadManifest(mPath)
            slot = _FindBranchSlot(manifest, job, Path(job.outputPath))
            if slot is not None:
                manifest["branches"][slot]["state"] = "cancelled"
                manifest["branches"][slot]["note"] = "cancelled via cu -cancel"
                WriteManifestAtomic(mPath, manifest)
                touched.add(mPath)
    for mPath in sorted(touched):
        claimed, fullManifest = ClaimBarrierIfReady(mPath)
        if claimed:
            _ProcessClaimedBarrier(mPath, fullManifest)


# ─── Top-Level CURSE Pipeline Entry (cu -curse) ───────────────────────────────

def _EntriesFromTarget(target: Path, *, charge: int | None, multiplicity: int | None,
                       spin: str, structureType: str, methodName: str, constraints: list[str],
                       nameOverride: str = "", top: int | None = None,
                       ewin: float | None = None) -> tuple[list[ExtendedInputEntry], bool]:
    """Convert CLI file target (`.cueif`, CREST `.out`, `.xyz`, or QC input/output) into CURSE species entries.

    Returns `(entries, fromCrestOutput)` where `fromCrestOutput=True` skips CREST and directly fans out conformers.
    """
    from .crest import IsCrestOutput
    from .eif import ReadEif
    from .info import SourceMolecule

    p = Path(target)
    if p.suffix.lower() == Defaults.extendedInputExtension.lower():
        entries, problems = ReadEif(p)
        if problems:
            raise agent.UsageError("; ".join(problems))
        return entries, False

    if IsCrestOutput(p):
        stem = nameOverride or p.stem.removesuffix(Defaults.crestExtra)
        entries, problems = FromCrest(
            p, top=top, ewin=ewin, baseName=stem, structureType=structureType,
            spin=spin, method=methodName, charge=charge, multiplicity=multiplicity,
        )
        if problems:
            raise agent.UsageError("; ".join(problems))
        return entries, True

    mol = SourceMolecule(p)
    if mol is None or not mol.coordinateList:
        raise agent.UsageError(f"Could not read molecular geometry from {p.name}.")
    effCharge = mol.charge if charge is None else charge
    effMult = mol.multiplicity if multiplicity is None else multiplicity
    effSpin = spin or (mol.spinState.value if isinstance(mol.spinState, SpinState) else "")
    entryName = nameOverride or p.stem
    return [ExtendedInputEntry(
        name=entryName, charge=effCharge, multiplicity=effMult, spin=effSpin,
        structureType=structureType, method=methodName,
        coordinates=list(mol.coordinateList), constraints=list(constraints),
    )], False


def RunCursePipeline(intent) -> list[TrackedJob]:
    """Execute `-curse` pipeline for `--smiles` or input files (`.cueif`, `.xyz`, CREST `.out`, etc.)."""
    from . import smiles as smilesMod
    from .crest import CrestJob, JobName as CrestJobName, Submit as SubmitCrest
    from .nevatouch import HookCommand
    from .jobs import DRY_RUN

    constraints = list(intent.constrain or [])
    structureType = "TS" if str(intent.structureType or "").upper() == "TS" else "Intermediate"
    dedupeEnabled = bool(Defaults.curseDedupe if intent.dedupe is None else intent.dedupe)
    tsHessian = (intent.tsHessian or Defaults.curseTsHessian or "readfc").strip().lower()

    spName, spBaseRoute = _ResolveSpPlan(intent.spMethod or "", intent.spRoute or "")
    trackedJobs: list[TrackedJob] = []

    workUnits: list[tuple[list[ExtendedInputEntry], bool]] = []
    if intent.smiles:
        nm = intent.name or "species"
        chosenMol, _, problem = smilesMod.SmilesMolecule(
            intent.smiles, nm, intent.rdkitConformers, int(intent.rdkitConformer or 1),
        )
        if chosenMol is None:
            raise agent.UsageError(f"--smiles: {problem}")
        ch = int(chosenMol.charge) if intent.charge is None else intent.charge
        mu = int(chosenMol.multiplicity) if intent.multiplicity is None else intent.multiplicity
        workUnits.append(([ExtendedInputEntry(
            name=nm, charge=ch, multiplicity=mu, spin=intent.spin or "",
            smiles=intent.smiles, structureType=structureType,
            method=intent.method or "", coordinates=list(chosenMol.coordinateList),
            constraints=constraints,
        )], False))
    else:
        for filePath in intent.files:
            entries, isCrestOut = _EntriesFromTarget(
                Path(filePath),
                charge=intent.charge,
                multiplicity=intent.multiplicity,
                spin=intent.spin or "",
                structureType=structureType,
                methodName=intent.method or "",
                constraints=constraints,
                nameOverride=intent.name or "" if len(intent.files) == 1 else "",
                top=intent.top,
                ewin=intent.ewin,
            )
            if isCrestOut:
                # Direct fan-out of conformer entries extracted from existing CREST output
                workUnits.append((entries, True))
            else:
                for entry in entries:
                    workUnits.append(([entry], False))

    for groupEntries, fromCrest in workUnits:
        if fromCrest:
            # All groupEntries are conformers of one species
            head = groupEntries[0]
            baseName = head.name.rsplit("_conf", 1)[0]
            spinEnum = _ResolveSpinEnum(head.spin, head.multiplicity or 1)
            optMethodKey = ResolveEntryMethod(
                head, defaultMethod=intent.method or "",
                structureDefaults={"Intermediate": intent.intMethod or "", "TS": intent.tsMethod or ""},
            )
            chosenOptName, optBaseRoute = _OptMethodRoute(optMethodKey, head.structureType)
            manifestPath = ManifestPath(baseName)
            spRoute, spBlocks = CompileSpRoute(spBaseRoute, spinEnum, head.multiplicity or 1, nbo=bool(intent.spNbo))
            manifest = {
                "version": CURSE_VERSION,
                "baseName": baseName,
                "species": {
                    "charge": head.charge,
                    "multiplicity": head.multiplicity,
                    "spin": spinEnum.value,
                    "structureType": head.structureType,
                    "constraints": list(head.constraints),
                    "skipCrest": True,
                    "dedupe": dedupeEnabled,
                    "tsHessian": tsHessian,
                    "top": intent.top,
                    "ewin": intent.ewin,
                    "noGates": bool(intent.noGates),
                },
                "optPlan": {
                    "methodName": chosenOptName,
                    "baseRoute": optBaseRoute,
                    "cpus": intent.cpus or Defaults.CPU,
                    "explicitCpus": intent.cpus is not None,
                    "memoryRatio": intent.memoryRatio,
                    "slurmMem": intent.slurmMem,
                    "wallTime": intent.wallTime,
                    "partition": intent.partition,
                    "cluster": intent.cluster,
                },
                "spStep": {
                    "kind": "SP",
                    "name": spName,
                    "route": spRoute,
                    "blocks": spBlocks,
                    "cpus": intent.spCpus or Defaults.CPU,
                    "explicitCpus": intent.spCpus is not None,
                    "memoryRatio": intent.spMemoryRatio,
                    "wallTime": intent.spWallTime or intent.wallTime,
                    "partition": intent.spPartition or intent.partition,
                    "cluster": intent.spCluster or intent.cluster,
                    "nbo": bool(intent.spNbo),
                    "checkpoint": bool(intent.spCheckpoint),
                },
                "barrierClaimed": False,
                "branches": {},
            }
            useBarrier = dedupeEnabled and len(groupEntries) > 1
            stepMode = NTS_BARRIER if useBarrier else NTS_SP
            if not agent.dryRun and useBarrier:
                WriteManifestAtomic(manifestPath, manifest)
            previews = []
            for entry in groupEntries:
                tracked, preview, _ = _SubmitOptBranch(entry, manifestPath, manifest, stepMode, dryRunPreview=agent.dryRun)
                previews.append(preview)
                if tracked is not None:
                    trackedJobs.append(tracked)
                    manifest["branches"][entry.name] = {
                        "jobName": tracked.name, "jobId": tracked.jobID, "cluster": tracked.cluster,
                        "trackedKey": tracked.key, "outputPath": str(Path(tracked.outputPath).resolve()),
                        "state": "running", "energyHartree": None,
                    }
            if not agent.dryRun and useBarrier and manifest["branches"]:
                WriteManifestAtomic(manifestPath, manifest)
            agent.Result({"species": baseName, "mode": "direct-fanout", "dedupe": useBarrier, "conformers": previews})
            continue

        entry = groupEntries[0]
        mol, _ = _MoleculeFromEntry(entry, intent.rdkitConformers, intent.rdkitConformer)
        spinEnum = _ResolveSpinEnum(entry.spin, mol.multiplicity)
        optMethodKey = ResolveEntryMethod(
            entry, defaultMethod=intent.method or "",
            structureDefaults={"Intermediate": intent.intMethod or "", "TS": intent.tsMethod or ""},
        )
        chosenOptName, optBaseRoute = _OptMethodRoute(optMethodKey, entry.structureType)
        compiledOptRoute, modredLines = CompileOptRoute(
            optBaseRoute, entry.structureType, spinEnum, mol.multiplicity, entry.constraints, tsHessian=tsHessian,
        )
        spRoute, spBlocks = CompileSpRoute(spBaseRoute, spinEnum, mol.multiplicity, nbo=bool(intent.spNbo))
        skipCrest = bool(intent.skipCrest) if intent.skipCrest is not None else bool(entry.skipCrest)

        manifestPath = ManifestPath(entry.name)
        manifest = {
            "version": CURSE_VERSION,
            "baseName": entry.name,
            "species": {
                "charge": mol.charge,
                "multiplicity": mol.multiplicity,
                "spin": spinEnum.value,
                "structureType": entry.structureType,
                "constraints": list(entry.constraints),
                "skipCrest": skipCrest,
                "dedupe": dedupeEnabled,
                "tsHessian": tsHessian,
                "top": intent.top,
                "ewin": intent.ewin,
                "noGates": bool(intent.noGates),
            },
            "optPlan": {
                "methodName": chosenOptName,
                "baseRoute": optBaseRoute,
                "cpus": intent.cpus or Defaults.CPU,
                "explicitCpus": intent.cpus is not None,
                "memoryRatio": intent.memoryRatio,
                "slurmMem": intent.slurmMem,
                "wallTime": intent.wallTime,
                "partition": intent.partition,
                "cluster": intent.cluster,
            },
            "spStep": {
                "kind": "SP",
                "name": spName,
                "route": spRoute,
                "blocks": spBlocks,
                "cpus": intent.spCpus or Defaults.CPU,
                "explicitCpus": intent.spCpus is not None,
                "memoryRatio": intent.spMemoryRatio,
                "wallTime": intent.spWallTime or intent.wallTime,
                "partition": intent.spPartition or intent.partition,
                "cluster": intent.spCluster or intent.cluster,
                "nbo": bool(intent.spNbo),
                "checkpoint": bool(intent.spCheckpoint),
            },
            "barrierClaimed": False,
            "branches": {},
        }

        if skipCrest:
            tracked, preview, _ = _SubmitOptBranch(entry, manifestPath, manifest, NTS_SP, dryRunPreview=agent.dryRun)
            if tracked is not None:
                trackedJobs.append(tracked)
            agent.Result({
                "species": entry.name,
                "mode": "skip-crest",
                "structureType": entry.structureType,
                "spin": spinEnum.value,
                "optRoute": compiledOptRoute,
                "modredLines": modredLines,
                "spRoute": spRoute,
                "spBlocks": spBlocks,
                **({"branch": preview} if preview else {}),
            })
            continue

        # Standard CURSE start: CREST search -> NTS_FANOUT hook -> N Opts -> Barrier -> M SPs
        crestMethod, crestOpts = _CrestMethodOptions(intent.crestMethod or "")
        crestConstraints = "\n".join(ConstraintsForCrest(entry.constraints))
        crestName = CrestJobName(entry.name)
        crestOut = (Path.cwd() / fileCreation(crestName, Defaults.outputExtension)).resolve()
        hookCmd = HookCommand(
            NTS_FANOUT,
            crestOut,
            cpus=intent.cpus or Defaults.CPU,
            memoryRatio=intent.memoryRatio,
            wallTime=intent.wallTime,
            partition=intent.partition,
            cluster=intent.cluster,
            chain=str(manifestPath.resolve()),
            noGates=bool(intent.noGates),
        )
        cJob = CrestJob(
            molecule=mol,
            name=crestName,
            charge=mol.charge,
            multiplicity=mol.multiplicity,
            method=crestMethod,
            options=crestOpts,
            constraints=crestConstraints,
            forceConstant=intent.forceConstant if intent.forceConstant is not None else 1.0,
            cpus=intent.cpus or Defaults.CPU,
            memory=intent.memoryRatio,
            wallTime=intent.wallTime,
            partition=intent.partition,
            cluster=intent.cluster,
            nevaTouch=NTS_FANOUT,
            chainFile=str(manifestPath.resolve()),
            hookCommand=hookCmd,
        )
        cJob.Apply()
        errs, warns = cJob.Check()
        if errs:
            agent.Skip(cJob.name, "; ".join(errs))
            continue
        for w in warns:
            agent.Warn(f"{cJob.name}: {w}")

        if not agent.dryRun:
            WriteManifestAtomic(manifestPath, manifest)
            SubmitCrest(cJob, trackedJobs)
        else:
            # Preview exact CREST files + manifest plan without submitting
            WriteManifestAtomic(manifestPath, manifest)
            for pWritten in cJob.Write(Path.cwd()):
                agent.Written(pWritten)
            agent.Written(manifestPath)
            _ = DRY_RUN

        agent.Result({
            "species": entry.name,
            "mode": "crest-fanout",
            "manifest": str(manifestPath),
            "crestJob": cJob.name,
            "crestCommand": cJob.CommandLine(),
            "structureType": entry.structureType,
            "spin": spinEnum.value,
            "optRoute": compiledOptRoute,
            "modredLines": modredLines,
            "spRoute": spRoute,
            "spBlocks": spBlocks,
            "dedupe": dedupeEnabled,
            "goodvibesAuto": False,
        })
    return trackedJobs


# ─── Self-test ────────────────────────────────────────────────────────────────

def Main() -> None:
    """Verify all 4 RSE route compilations, ORCA stability injection, and atomic barrier claiming."""
    import tempfile
    from .catalog import Catalog
    Catalog.Load()
    # 1. Intermediate CSS vs OSS
    intCss, m1 = CompileOptRoute("B3LYP/6-31G(d)", "Intermediate", SpinState.CSS, 1)
    assert intCss == "B3LYP/6-31G(d) opt freq" and not m1, intCss
    spCss, bCss = CompileSpRoute("M06/def2TZVP {smd}", SpinState.CSS, 1)
    assert spCss == "M06/def2TZVP {smd}" and bCss == []
    spOss, bOss = CompileSpRoute("M06/def2TZVP {smd}", SpinState.OSS, 1, nbo=True)
    assert "stable=opt" in spOss and "guess=mix" in spOss and "geom=allcheck" in spOss and bOss == [], spOss

    # 2. TS CSS (`readfc` default vs `calcfc`)
    tsCss, m2 = CompileOptRoute("B3LYP/6-31G(d) opt freq {smd}", "TS", SpinState.CSS, 1, ["B 1 2 F"])
    assert "opt=modredundant freq" in tsCss and "opt=(ts,readfc,noeigen,nofreeze) freq" in tsCss and m2 == ["B 1 2 F"]
    tsCssCal, _ = CompileOptRoute("B3LYP/6-31G(d) opt freq {smd}", "TS", SpinState.CSS, 1, ["B 1 2 F"], tsHessian="calcfc")
    assert "opt=(ts,calcfc,noeigen,nofreeze) freq" in tsCssCal

    # 3. TS Open-Shell: ALWAYS enforces calcfc after Stab even if readfc asked
    tsOss, _ = CompileOptRoute("B3LYP/6-31G(d) opt freq {smd}", "TS", SpinState.OSS, 1, ["B 1 2 F"], tsHessian="readfc")
    stages = tsOss.split(STAGE_JOIN)
    assert len(stages) == 3
    assert "opt=modredundant freq" in stages[0]
    assert "stable=opt" in stages[1] and "guess=mix" in stages[1]
    assert "opt=(ts,calcfc,noeigen,nofreeze) freq" in stages[2], stages

    # 4. ORCA Open-Shell SP injection
    orcaRoute, orcaBlocks = CompileSpRoute("DLPNO-CCSD(T) def2-TZVP", SpinState.OPEN, 3)
    assert "DLPNO-CCSD(T)" in orcaRoute and orcaBlocks == [ORCA_STAB_BLOCK]
    injected = InjectOrcaStabInText("%pal nprocs 16\nend\n! DLPNO-CCSD(T) def2-TZVP\n* xyz 0 3\nO 0 0 0\n*")
    assert "STABPerform true" in injected and "STABRestartUHFifUnstable true" in injected

    # 5. Atomic manifest & ClaimBarrierIfReady
    with tempfile.TemporaryDirectory() as tmp:
        mp = ManifestPath("testmol", Path(tmp))
        WriteManifestAtomic(mp, {
            "version": 1, "baseName": "testmol", "barrierClaimed": False,
            "branches": {"c1": {"state": "converged"}, "c2": {"state": "running"}},
        })
        claimed, _ = ClaimBarrierIfReady(mp)
        assert not claimed
        manifest = ReadManifest(mp)
        manifest["branches"]["c2"]["state"] = "cancelled"
        WriteManifestAtomic(mp, manifest)
        c1, _ = ClaimBarrierIfReady(mp)
        c2, _ = ClaimBarrierIfReady(mp)
        assert c1 is True and c2 is False

    print("CURSE RSE & manifest check: passed.")


if __name__ == "__main__":
    Main()
