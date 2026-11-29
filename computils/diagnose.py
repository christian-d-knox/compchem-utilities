"""Mmap-fast failure classification, pre-SP quality gates, and diagnostic warnings for CompUtils & NTS.

Consumed uniformly by `cu -info`, `cu -st`, and `nevatouch.py`. Uses existing `fileops` extractors and `recover`
checkers with zero Textual imports and zero top-level dependency cycles.
"""
from dataclasses import asdict, dataclass, field
from pathlib import Path
import subprocess

import regex

from .defaults import Defaults
from .elements import ATOMIC_NUMBERS, MoleculeElements
from .fileops  import (ExtractCoords, ExtractOutOfSteps, ExtractProgram, ExtractTermination, HasContent,
                       MapFile, StageSpans, TERMINATION_TAIL)
from .recover  import ConstraintsOverlapEigenvector, MutateRouteForOss

# ─── Diagnosis Codes & Retry-Budget Categories ────────────────────────────────

OUT_OF_STEPS           = "OUT_OF_STEPS"
WALLTIME_TIMEOUT       = "WALLTIME_TIMEOUT"
OOM_KILL               = "OOM_KILL"
INTERNAL_COORD_CRASH   = "INTERNAL_COORD_CRASH"
SCF_FAILURE            = "SCF_FAILURE"
IMAG_FREQ_GATE         = "IMAG_FREQ_GATE"
TS_EIGENVECTOR_MISMATCH = "TS_EIGENVECTOR_MISMATCH"
INHERITED_FROZEN       = "INHERITED_FROZEN"
DISK_FULL              = "DISK_FULL"
INPUT_SYNTAX_ERROR     = "INPUT_SYNTAX_ERROR"
ENV_BINARY_MISSING     = "ENV_BINARY_MISSING"
OSS_COLLAPSE           = "OSS_COLLAPSE"
HIGH_T1_DIAGNOSTIC     = "HIGH_T1_DIAGNOSTIC"
SPIN_CONTAMINATION     = "SPIN_CONTAMINATION"
NBO3_TRANSITION_METAL  = "NBO3_TRANSITION_METAL"
UNKNOWN_ERROR          = "UNKNOWN_ERROR"

CAT_OUT_OF_STEPS   = "outOfSteps"
CAT_WALLTIME       = "walltime"
CAT_OOM            = "oom"
CAT_INTERNAL_COORD = "internalCoord"
CAT_SCF            = "scf"
CAT_IMAG           = "imag"
CAT_OSS            = "oss"

HARTREE_TO_KCAL = 627.509474

# Metal atomic-number sets for T1 and NBO 3.1 thresholds
_TM_3D = frozenset(range(21, 31))   # Sc - Zn
_TM_4D = frozenset(range(39, 49))   # Y  - Cd
_DF_METALS = frozenset(range(21, 31)) | frozenset(range(39, 49)) | frozenset(range(57, 81)) | frozenset(range(89, 104))

# ─── Pre-Compiled Signatures (No Runtime Regex Compilation Inside Loops) ──────

_TAIL_WINDOW = 128 * 1024

_GAUSSIAN_LINK_RE = regex.compile(rb"Error termination via Lnk1e in .*/l(\d+)\.exe", regex.IGNORECASE)
_ORCA_IJ_MEM_RE = regex.compile(
    rb"MemPerIJPair\s+([-\d.]+)\s+MB\s*>\s*MemAvailable\s+([-\d.]+)\s+MB",
    regex.IGNORECASE,
)
_ORCA_T1_RE = regex.compile(rb"T1 diagnostic\s+\.*\s+([0-9.]+)", regex.IGNORECASE)

_DISK_FULL_NEEDLES = (
    b"No space left on device",
    b"Disk quota exceeded",
)
_OOM_NEEDLES = (
    b"galloc: could not allocate memory",
    b"Not enough memory",
    b"malloc failed",
    b"not enough memory to treat a single IJ-pair",
    b"Erroneous write",
    b"OUT_OF_MEMORY",
    b"oom-kill",
)
_SLURM_TIMEOUT_NEEDLES = (
    b"DUE TO TIME LIMIT",
    b"TIME LIMIT",
)
_INTERNAL_COORD_NEEDLES = (
    b"FormBX had a problem",
    b"Error in internal coordinates",
    b"Curvilinear step not converged",
    b"Bend failed for angle",
    b"Linear angle",
    b"Error termination request processed by link 9999",
)
_SCF_NEEDLES = (
    b"Convergence failure -- run terminated",
    b"Density matrix is not changing",
    b"SCF NOT CONVERGED",
)
_INPUT_SYNTAX_NEEDLES = (
    b"QPERR",
    b"Atomic number out of range",
    b"End of file reading basis center",
    b"The combination of multiplicity",
    b"Unknown identifier",
)
_ENV_MISSING_NEEDLES = (
    b"gaunbo7: command not found",
    b"g16: command not found",
    b"orca: command not found",
    b"crest: command not found",
)
_NBO3_BANNER_NEEDLE = b"Gaussian NBO Version 3.1"
_FORMULA_EL_RE = regex.compile(r"[A-Z][a-z]?")


@dataclass(frozen=True)
class Diagnosis:
    """Structured diagnostic result shared by `-info`, `-st`, and `nevatouch`."""
    code:         str
    severity:     str                    # "error" | "warning"
    category:     str                    # retry budget key or ""
    program:      str                    # ".gjf" | ".inp" | "CREST" | ""
    stage:        int                    # 1-based stage index
    link:         str                    # Gaussian link number (e.g. "502") or ""
    summary:      str
    details:      dict = field(default_factory=dict)
    recoverable:  bool = False
    suggestedFix: str  = ""

    def ToDict(self) -> dict:
        payload = asdict(self)
        return {key: val for key, val in payload.items() if val or key in ("recoverable",)}


def _AnyNeedle(data, needles: tuple[bytes, ...], start: int, end: int) -> bytes | None:
    for needle in needles:
        if data.find(needle, start, end) >= 0:
            return needle
    return None


def QuerySlurmState(jobID: str, cluster: str = "") -> str:
    """Return normalized SLURM state via `sacct -j <jobID>` (e.g. 'TIMEOUT', 'OUT_OF_MEMORY'), or '' if unavailable."""
    if not jobID:
        return ""
    cmd = ["sacct", "-j", str(jobID), "-o", "State", "-P", "-n", "-X"]
    if cluster:
        cmd += ["-M", cluster]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    for line in result.stdout.splitlines():
        token = line.strip().upper().split()[0] if line.strip() else ""
        if token:
            return token.split("+", 1)[0]
    return ""


def _ExtractSlurmErrorHint(outputPath: Path) -> bytes:
    """Inspect sibling `.err` / `slurm-*.out` hints briefly if present, else empty."""
    stemErr = outputPath.with_suffix(".err")
    if HasContent(stemErr):
        try:
            with MapFile(stemErr) as errData:
                return bytes(errData[-min(len(errData), 8192):])
        except OSError:
            pass
    return b""


def _LastLinkNumber(data, start: int, end: int) -> str:
    matches = _GAUSSIAN_LINK_RE.findall(data[start:end])
    return matches[-1].decode("ascii", errors="replace") if matches else ""


# ─── Tier 1 & Tier 2 Failure Classifier ───────────────────────────────────────

def DiagnoseOutput(path: Path, jobID: str = "", cluster: str = "", facts: dict | None = None,
                   slurmState: str | None = None) -> Diagnosis | None:
    """Classify a failed or abnormal job output into Tier 1 (recoverable) or Tier 2 (halt) `Diagnosis`.

    Returns `None` when the output terminated normally with no fatal error signature.
    """
    path = Path(path)
    if not path.is_file():
        return None
    if not HasContent(path):
        state = slurmState if slurmState is not None else QuerySlurmState(jobID, cluster)
        if state == "TIMEOUT":
            return Diagnosis(WALLTIME_TIMEOUT, "error", CAT_WALLTIME, "", 1, "",
                             "Job timed out before writing output (SLURM TIMEOUT).",
                             {"slurmState": state}, recoverable=True,
                             suggestedFix="Increase SLURM walltime and resubmit.")
        if state == "OUT_OF_MEMORY":
            return Diagnosis(OOM_KILL, "error", CAT_OOM, "", 1, "",
                             "Job killed by SLURM OUT_OF_MEMORY before writing output.",
                             {"slurmState": state}, recoverable=bool(Defaults.ntsAutoEscalateOom),
                             suggestedFix="Increase memory allocation within node limits.")
        return Diagnosis(UNKNOWN_ERROR, "error", "", "", 1, "",
                         f"{path.name} is empty (no termination line).", recoverable=False)

    with MapFile(path) as data:
        program = ExtractProgram(data, path.suffix)
        spans = StageSpans(data, program) if program else [(0, len(data), ExtractTermination(data, -TERMINATION_TAIL))]
        if not spans:
            spans = [(0, len(data), "")]
        stageNum = len(spans)
        spanStart, spanEnd, termination = spans[-1]
        windowStart = max(spanStart, spanEnd - _TAIL_WINDOW)
        link = _LastLinkNumber(data, windowStart, spanEnd) if program == Defaults.gaussianExtension else ""
        normal = bool(termination) and termination != Defaults.terminationVariants[2]

        # Normal termination still shouldn't trigger failure classification
        if normal:
            return None

        # Check out-of-steps first (even when accompanied by Gaussian L9999)
        if ExtractOutOfSteps(data, spanStart, spanEnd, program):
            return Diagnosis(OUT_OF_STEPS, "error", CAT_OUT_OF_STEPS, program, stageNum, link,
                             f"Optimization ran out of steps in stage {stageNum}.",
                             {"stage": stageNum}, recoverable=True,
                             suggestedFix="Restart from last converged geometry.")

        # Check Disk Full before OOM (Erroneous write appears on both)
        if _AnyNeedle(data, _DISK_FULL_NEEDLES, windowStart, spanEnd) is not None:
            return Diagnosis(DISK_FULL, "error", "", program, stageNum, link,
                             "Write failure caused by full scratch disk or exceeded quota.",
                             recoverable=False, suggestedFix="Free scratch/project disk space before retrying.")

        # Check ORCA MemPerIJPair explicitly before generic OOM / SLURM checks
        ijMatch = _ORCA_IJ_MEM_RE.search(data[windowStart:spanEnd])
        if ijMatch is not None:
            memPair = float(ijMatch.group(1))
            memAvail = float(ijMatch.group(2))
            return Diagnosis(OOM_KILL, "error", CAT_OOM, program, stageNum, link,
                             f"ORCA MemPerIJPair ({memPair:.1f} MB) exceeded available memory ({memAvail:.1f} MB).",
                             {"memPerIJPairMB": memPair, "memAvailableMB": memAvail},
                             recoverable=bool(Defaults.ntsAutoEscalateOom),
                             suggestedFix="Raise per-core memory and/or step down power-of-2 cores with +20% Slurm buffer.")

        # Explicit missing-termination checks: check SLURM state and sibling .err
        state = slurmState if slurmState is not None else ("" if termination else QuerySlurmState(jobID, cluster))
        errTail = _ExtractSlurmErrorHint(path) if not termination else b""

        if (state == "OUT_OF_MEMORY"
                or _AnyNeedle(data, _OOM_NEEDLES, windowStart, spanEnd) is not None
                or (errTail and any(n in errTail for n in (b"OUT_OF_MEMORY", b"oom-kill")))):
            return Diagnosis(OOM_KILL, "error", CAT_OOM, program, stageNum, link,
                             f"Job terminated due to memory exhaustion ({state or link or 'OOM'}).",
                             {"slurmState": state} if state else {},
                             recoverable=bool(Defaults.ntsAutoEscalateOom),
                             suggestedFix="Increase memory ratio / re-size cores within node ceilings.")

        if (state == "TIMEOUT"
                or _AnyNeedle(data, _SLURM_TIMEOUT_NEEDLES, windowStart, spanEnd) is not None
                or (errTail and any(n in errTail for n in _SLURM_TIMEOUT_NEEDLES))):
            return Diagnosis(WALLTIME_TIMEOUT, "error", CAT_WALLTIME, program, stageNum, link,
                             f"Job hit SLURM walltime limit in stage {stageNum}.",
                             {"slurmState": state or "TIMEOUT"}, recoverable=True,
                             suggestedFix="Restart from last geometry with next higher walltime.")

        if _AnyNeedle(data, _ENV_MISSING_NEEDLES, windowStart, spanEnd) is not None:
            return Diagnosis(ENV_BINARY_MISSING, "error", "", program, stageNum, link,
                             "Required quantum chemistry executable was not found on compute node.",
                             recoverable=False, suggestedFix="Fix module / PATH configuration before resubmitting.")

        if _AnyNeedle(data, _INPUT_SYNTAX_NEEDLES, spanStart, spanEnd) is not None or link == "101":
            return Diagnosis(INPUT_SYNTAX_ERROR, "error", "", program, stageNum, link,
                             "Job failed due to input syntax, basis specification, or charge/multiplicity error.",
                             recoverable=False, suggestedFix="Fix the route/basis/input syntax.")

        if _AnyNeedle(data, _SCF_NEEDLES, windowStart, spanEnd) is not None or link == "502":
            return Diagnosis(SCF_FAILURE, "error", CAT_SCF, program, stageNum, link,
                             f"SCF convergence failure in stage {stageNum}" + (f" (Link {link})" if link else "") + ".",
                             recoverable=True, suggestedFix="Escalate SCF convergence keywords (NoVarAcc -> NoIncFock -> XQC / SlowConv).")

        # Internal coordinate crashes (L103, FormBX, Curvilinear step); check after outOfSteps & SCF
        if (link == "103" or _AnyNeedle(data, _INTERNAL_COORD_NEEDLES[:-1], windowStart, spanEnd) is not None):
            return Diagnosis(INTERNAL_COORD_CRASH, "error", CAT_INTERNAL_COORD, program, stageNum, link,
                             f"Internal coordinate / geometry step failure in stage {stageNum}" + (f" (Link {link})" if link else "") + ".",
                             recoverable=True, suggestedFix="Restart from last geometry with opt=cartesian (or gic for >100 atoms).")

        return Diagnosis(UNKNOWN_ERROR, "error", "", program, stageNum, link,
                         f"Job ended abnormally in stage {stageNum}" + (f" (Link {link})" if link else "") + ".",
                         {"termination": termination} if termination else {},
                         recoverable=False, suggestedFix="Inspect output via `cu -info` or `cu -scrape`.")


# ─── Global Pre-SP Quality Gates ──────────────────────────────────────────────

def _FinalOptStage(facts: dict) -> tuple[dict, int]:
    stages = facts.get("stages")
    if isinstance(stages, list) and stages:
        return stages[-1], len(stages)
    return facts, 1


def _RunsTokens(stage: dict) -> set[str]:
    runs = stage.get("runs") or ()
    if isinstance(runs, str):
        return {part.strip() for part in runs.split("+") if part.strip()}
    return {str(part).strip() for part in runs if str(part).strip()}


def _IsPureModRedStage(stage: dict) -> bool:
    runs = _RunsTokens(stage)
    return "ModRed" in runs and "Opt" not in runs and "OptTS" not in runs


def _IsTsStage(stage: dict, isTs: bool | None) -> bool:
    if isTs is not None:
        return isTs
    runs = _RunsTokens(stage)
    if "OptTS" in runs:
        return True
    route = stage.get("route", "").lower()
    return "opt" in route and "ts" in route.replace("(", " ").replace(")", " ").replace(",", " ").split()


def DiagnosePreSpGates(facts: dict, expectedConstraints: list[str] | None = None,
                       isTs: bool | None = None) -> list[Diagnosis]:
    """Run global quality gates before an Opt -> SP transition (`INHERITED_FROZEN`, `IMAG_FREQ_GATE`, `TS_EIGENVECTOR_MISMATCH`)."""
    if not facts or facts.get("kind") != "output":
        return []
    stage, stageNum = _FinalOptStage(facts)
    program = facts.get("program", "")
    # Pure intentional ModRed jobs have deliberate frozen coords and constraint curvatures
    if _IsPureModRedStage(stage):
        return []

    findings: list[Diagnosis] = []
    # 1. Unintended inherited frozen coordinates on Opt / OptTS
    constraints = stage.get("constraints") or []
    inherited = [c for c in constraints if c.get("inherited")]
    if inherited:
        findings.append(Diagnosis(
            INHERITED_FROZEN, "error", "", program, stageNum, "",
            f"Stage {stageNum} finished with {len(inherited)} unintended inherited frozen coordinate(s) (! Frozen).",
            {"inheritedConstraints": inherited}, recoverable=False,
            suggestedFix="Re-run with `nofreeze` (or standalone coordinates without Geom=AllCheck).",
        ))

    # 2. Imaginary frequency check (only when frequencies were actually computed)
    tsMode = _IsTsStage(stage, isTs)
    hasFreqs = "frequencies" in stage or "imaginaryFrequencies" in stage
    imag = list(stage.get("imaginaryFrequencies") or [])
    if hasFreqs:
        cutoff = float(Defaults.ntsImagCutoff)
        if not tsMode and len(imag) > 0:
            maxMag = max(abs(val) for val in imag)
            recoverable = maxMag < cutoff
            findings.append(Diagnosis(
                IMAG_FREQ_GATE, "error", CAT_IMAG, program, stageNum, "",
                f"Intermediate converged with {len(imag)} imaginary frequency(ies): {imag}.",
                {"imagFreqs": imag, "modeIndices": list(range(len(imag))), "isTs": False},
                recoverable=recoverable,
                suggestedFix=("Displace along small imaginary mode(s) via cclib and re-optimize."
                              if recoverable else f"Large imaginary mode (>= {cutoff:.0f} cm^-1): inspect geometry manually."),
            ))
        elif tsMode and len(imag) == 0:
            findings.append(Diagnosis(
                IMAG_FREQ_GATE, "error", CAT_IMAG, program, stageNum, "",
                "TS optimization converged to a minimum (0 imaginary frequencies).",
                {"imagFreqs": [], "isTs": True}, recoverable=False,
                suggestedFix="Inspect TS guess or constrained ModRed geometry manually.",
            ))
        elif tsMode and len(imag) > 1:
            strongFirst = imag[0] < -50.0
            smallSpurious = max(abs(val) for val in imag[1:]) < 50.0
            recoverable = strongFirst and smallSpurious
            findings.append(Diagnosis(
                IMAG_FREQ_GATE, "error", CAT_IMAG, program, stageNum, "",
                f"TS optimization converged with {len(imag)} imaginary frequencies (expected 1): {imag}.",
                {"imagFreqs": imag, "spuriousIndices": list(range(1, len(imag))), "isTs": True},
                recoverable=recoverable,
                suggestedFix=("Displace along spurious secondary mode(s) via cclib and re-run OptTS."
                              if recoverable else "Multiple strong imaginary modes: inspect TS guess manually."),
            ))

    # 3. TS Eigenvector check against expectedConstraints when TS has exactly 1 imaginary mode
    if tsMode and hasFreqs and len(imag) == 1 and expectedConstraints:
        tsVec = stage.get("tsEigenvector") or []
        if not ConstraintsOverlapEigenvector(expectedConstraints, tsVec):
            findings.append(Diagnosis(
                TS_EIGENVECTOR_MISMATCH, "error", "", program, stageNum, "",
                "TS imaginary eigenvector does not match any constrained forming/breaking bond coordinate.",
                {"tsEigenvector": tsVec[:3], "expectedConstraints": expectedConstraints},
                recoverable=False,
                suggestedFix="Inspect `tsEigenvector` with `cu -info`; the saddle mode moved onto an unrelated coordinate.",
            ))

    return findings


# ─── Tier 3 Diagnostic Warnings ───────────────────────────────────────────────

def _DetectMetalClass(path: Path, facts: dict | None = None) -> tuple[bool, bool, bool]:
    """Return (hasAnyDfMetal, has3dTm, has4dTm) from formula or coordinates in `path`."""
    formula = (facts or {}).get("formula", "")
    if formula:
        elements = set(_FORMULA_EL_RE.findall(formula))
    else:
        try:
            with MapFile(path) as data:
                prog = ExtractProgram(data, path.suffix)
                coords = ExtractCoords(data, prog)[0] if prog else []
        except OSError:
            coords = []
        elements = MoleculeElements(coords)
    nums = {ATOMIC_NUMBERS.get(sym, 0) for sym in elements}
    return bool(nums & _DF_METALS), bool(nums & _TM_3D), bool(nums & _TM_4D)


def _ReadSiblingEnergy(cudfPath: Path) -> float | None:
    """Read highest-priority converged SCF/SP energy (Hartree) from a sibling .cudf datafile."""
    if not cudfPath.is_file():
        return None
    from .datafile import _ReadSections
    entries = _ReadSections(cudfPath)
    if not entries:
        return None
    ordered = sorted(entries, key=lambda pair: (0 if "Single Point" in pair[0] else 1))
    for _, values in ordered:
        raw = values.get("energy")
        if raw is not None:
            try:
                return float(str(raw).split()[0])
            except ValueError:
                pass
    return None


def _CheckMulticonfigEvidence(path: Path, ossEnergy: float | None) -> tuple[bool, str]:
    """Compare sibling CSS / Triplet .cudf files when OSS collapsed (`E(CSS) ~= E(Trip)` & `E(OSS)` below/near)."""
    stem = path.stem
    for suffix in ("_re", "_SP", "_OSS", "_oss"):
        if stem.endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    parent = path.parent
    eCss = next((e for cand in (f"{stem}_CSS.cudf", f"{stem}_css.cudf")
                 if (e := _ReadSiblingEnergy(parent / cand)) is not None), None)
    eTrip = next((e for cand in (f"{stem}_Trip.cudf", f"{stem}_trip.cudf", f"{stem}_Triplet.cudf", f"{stem}_T.cudf")
                  if (e := _ReadSiblingEnergy(parent / cand)) is not None), None)
    if eCss is None or eTrip is None:
        return False, ""
    gapKcal = abs(eCss - eTrip) * HARTREE_TO_KCAL
    if gapKcal <= 5.0 and (ossEnergy is None or ossEnergy <= min(eCss, eTrip) + 1e-4):
        return True, (
            f"Sibling CSS ({eCss:.6f} Eh) and Triplet ({eTrip:.6f} Eh) are within {gapKcal:.2f} kcal/mol "
            f"with OSS collapsed: hard evidence of strong multiconfigurational character."
        )
    return False, ""


def CollectWarnings(path: Path, facts: dict | None = None, expectedSpin: str = "") -> list[Diagnosis]:
    """Collect Tier 3 non-halting diagnostic warnings (`OSS_COLLAPSE`, `HIGH_T1_DIAGNOSTIC`, `SPIN_CONTAMINATION`, `NBO3_TRANSITION_METAL`)."""
    path = Path(path)
    if not HasContent(path):
        return []
    facts = facts or {}
    stage, stageNum = _FinalOptStage(facts)
    program = facts.get("program", "")
    route = stage.get("route", "") or facts.get("route", "")
    routeLower = route.lower()
    s2 = stage.get("s2") if "s2" in stage else facts.get("s2")
    mult = stage.get("multiplicity") or facts.get("multiplicity")
    spinLabel = (stage.get("spin") or facts.get("spin") or "").lower()
    energy = stage.get("energy") if "energy" in stage else facts.get("energy")

    warnings: list[Diagnosis] = []

    # 1. OSS collapse check (defaults always put guess=mix + stable=opt)
    ossExpected = (expectedSpin.lower() == "oss" or spinLabel == "oss"
                   or ("guess" in routeLower and "mix" in routeLower))
    if (mult == 1 or mult is None) and ossExpected and s2 is not None and float(s2) < float(Defaults.ossSpinThreshold):
        needsFix = MutateRouteForOss(route) is not None
        hasMulti, multiNote = _CheckMulticonfigEvidence(path, energy)
        msg = (
            f"Open-shell singlet collapsed to closed-shell (<S**2> = {float(s2):.4f} < {Defaults.ossSpinThreshold})."
            + (f" {multiNote}" if multiNote else " Multiconfigurational behavior suspected.")
        )
        warnings.append(Diagnosis(
            OSS_COLLAPSE, "warning", CAT_OSS if needsFix else "", program, stageNum, "", msg,
            {"s2": float(s2), "multiconfigEvidence": hasMulti},
            recoverable=needsFix,
            suggestedFix=("Retry once with `guess=mix stable=opt`."
                          if needsFix else "Inspect multireference character / compare CSS vs Triplet."),
        ))

    # 2. Spin contamination on open-shell (mult > 1)
    if isinstance(mult, int) and mult > 1 and s2 is not None:
        spinS = (mult - 1) / 2.0
        ideal = spinS * (spinS + 1.0)
        delta = abs(float(s2) - ideal)
        if delta > 0.25:
            warnings.append(Diagnosis(
                SPIN_CONTAMINATION, "warning", "", program, stageNum, "",
                f"Notable spin contamination: <S**2> = {float(s2):.4f} vs ideal S(S+1) = {ideal:.4f} (|delta| = {delta:.4f}).",
                {"s2": float(s2), "idealS2": ideal, "delta": round(delta, 4)},
                recoverable=False, suggestedFix="Review UKS/UHF spin density and consider ROB3LYP / CCSD(T) checks.",
            ))

    hasAnyMetal, has3d, has4d = _DetectMetalClass(path, facts)
    with MapFile(path) as data:
        # 3. ORCA T1 diagnostic
        t1Matches = _ORCA_T1_RE.findall(data)
        if t1Matches:
            t1 = float(t1Matches[-1])
            limit = 0.050 if has3d else (0.045 if has4d else 0.020)
            if t1 > limit:
                warnings.append(Diagnosis(
                    HIGH_T1_DIAGNOSTIC, "warning", "", program, stageNum, "",
                    f"ORCA T1 diagnostic ({t1:.4f}) exceeds threshold ({limit:.3f}): significant multireference character.",
                    {"t1": t1, "limit": limit}, recoverable=False,
                    suggestedFix="Report T1 loudly; evaluate multireference methods if needed.",
                ))
        # 4. NBO 3.1 on transition metal
        if hasAnyMetal and data.find(_NBO3_BANNER_NEEDLE) >= 0:
            warnings.append(Diagnosis(
                NBO3_TRANSITION_METAL, "warning", "", program, stageNum, "",
                "Gaussian internal NBO 3.1 ran on a transition-metal complex (Val(np) vs Ryd(np) NPA charge artifact).",
                {"nboVersion": "3.1"}, recoverable=False,
                suggestedFix="Re-run with NBO 7.0 (`pop=nbo7read`) before trusting metal NPA charges.",
            ))

    return warnings


def Main() -> None:
    """Self-test failure signature classification and pre-SP quality gates."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        l502 = d / "scf.out"
        l502.write_text(
            " Entering Gaussian System\n # b3lyp/6-31g(d) opt\n Convergence failure -- run terminated.\n"
            " Error termination via Lnk1e in /opt/g16/l502.exe at Sun Nov 29.\n",
            encoding="utf-8",
        )
        diag = DiagnoseOutput(l502)
        assert diag is not None and diag.code == SCF_FAILURE and diag.recoverable is True, diag

        orca = d / "orca_oom.out"
        orca.write_text(
            "! DLPNO-CCSD(T) def2-TZVP\n"
            "Error (ORCA/RI_LocalTransformation): not enough memory to treat a single IJ-pair\n"
            "Process  4: MemPerIJPair  5181.7 MB > MemAvailable -180361.6 MB\n",
            encoding="utf-8",
        )
        oDiag = DiagnoseOutput(orca)
        assert oDiag is not None and oDiag.code == OOM_KILL and oDiag.recoverable is True
        assert oDiag.details["memPerIJPairMB"] == 5181.7

    gates = DiagnosePreSpGates({
        "kind": "output",
        "program": ".gjf",
        "runs": ["Opt", "Freq"],
        "route": "# b3lyp/6-31g(d) opt freq",
        "frequencies": [-45.0, 120.0],
        "imaginaryFrequencies": [-45.0],
    })
    assert len(gates) == 1 and gates[0].code == IMAG_FREQ_GATE and gates[0].recoverable is True
    print("Diagnostics check: passed.")


if __name__ == "__main__":
    Main()
