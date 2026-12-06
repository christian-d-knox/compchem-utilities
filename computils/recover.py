"""Bounded autonomous recovery calculators and safe numerical mutators for the Neva-Touch Scheduler.

Rules:
- Never alters the physical chemistry model (functional, basis, dispersion, solvation, charge, multiplicity).
- Only adjusts numerical solver controls, coordinate systems, bounded normal-mode displacements (`cclib`), and
  resource sizing within node ceilings (`Defaults.ntsMaxWallTime`, `ntsMaxNodeMemoryGB`, `ntsMinCpus`).
- Keeps zero imports from `jobs.py`, `nevatouch.py`, or Textual so the module dependency graph stays strictly acyclic.
"""
import math
from pathlib import Path

import regex

from .defaults import Defaults
from .elements import ATOMIC_SYMBOLS

_OPT_OPTION_SPLIT_RE = regex.compile(r"[(),]")
_ATOM_INDEX_RE = regex.compile(r"(\d+)$")
_CONSTRAINT_TOKENS = {"B": 2, "A": 3, "D": 4}
_ORCA_SCF_BLOCK_RE = regex.compile(r"(?is)(%scf\b)(.*?)(\bend\b)")
_ORCA_MAXITER_RE = regex.compile(r"(?im)\bMaxIter\b")

# SCF escalation ladder stages for Gaussian and ORCA
SCF_STEPS_GAUSSIAN = (
    ("novaracc", "SCF=NoVarAcc"),
    ("noincfock", "SCF=NoIncFock"),
    ("xqc", "SCF=(XQC,MaxConventionalCycles=128)"),
)


def _KeywordPattern(keyword: str):
    return regex.compile(rf"(?i){keyword}(?:[=(].*)?")


def _KeywordAt(tokens: list[str], keyword: str) -> int | None:
    pattern = _KeywordPattern(keyword)
    return next((index for index, token in enumerate(tokens) if pattern.fullmatch(token)), None)


def _KeywordOptions(token: str) -> list[str]:
    _, _, options = token.partition("=") if "=" in token else token.partition("(")
    return [option.strip() for option in _OPT_OPTION_SPLIT_RE.split(options) if option.strip()]


def _FormatKeyword(keyword: str, options: list[str]) -> str:
    if not options:
        return keyword
    if len(options) == 1:
        return f"{keyword}={options[0]}"
    return f"{keyword}=({','.join(options)})"


def _SetKeywordOption(tokens: list[str], keyword: str, additions: list[str],
                      removePrefixes: tuple[str, ...] = ()) -> list[str]:
    """Return a copy of `tokens` merging `additions` into `keyword=...`, removing any option matching `removePrefixes`."""
    out = list(tokens)
    index = _KeywordAt(out, keyword)
    if index is None:
        out.append(_FormatKeyword(keyword, additions))
        return out
    options = [
        opt for opt in _KeywordOptions(out[index])
        if not any(opt.lower().startswith(prefix.lower()) for prefix in removePrefixes)
    ]
    existingLower = {opt.lower() for opt in options}
    for item in additions:
        keyLower = item.split("=")[0].lower()
        if item.lower() not in existingLower and keyLower not in {opt.split("=")[0].lower() for opt in options}:
            options.append(item)
            existingLower.add(item.lower())
    out[index] = _FormatKeyword(keyword, options)
    return out


# ─── Resource Escalation Calculators ──────────────────────────────────────────

def NextWallTime(current: str | None) -> str | None:
    """Return the next higher integer-hour walltime from Defaults.ntsWallTimeSteps <= ntsMaxWallTime, or None."""
    try:
        curVal = int(str(current or Defaults.wallTime).strip())
        maxVal = int(str(Defaults.ntsMaxWallTime).strip())
    except ValueError:
        return None
    candidates: list[int] = []
    for raw in Defaults.ntsWallTimeSteps:
        try:
            hours = int(str(raw).strip())
        except ValueError:
            continue
        if curVal < hours <= maxVal:
            candidates.append(hours)
    if not candidates:
        if curVal < maxVal:
            return str(maxVal)
        return None
    return str(min(candidates))


def EscalateGaussianMemory(cpus: int, currentRatio: float) -> tuple[int, float] | None:
    """Increase per-core memory ratio up to Defaults.ntsMaxMemoryRatio within ntsMaxNodeMemoryGB, or None."""
    if cpus < 1 or currentRatio <= 0:
        return None
    ceiling = float(Defaults.ntsMaxMemoryRatio)
    if currentRatio >= ceiling - 1e-6:
        return None
    stepped = min(ceiling, max(round(currentRatio + 2.0, 2), round(currentRatio * 1.5, 1)))
    if stepped <= currentRatio + 1e-6:
        return None
    totalSlurm = math.ceil(cpus * stepped) + int(Defaults.memoryBuffer)
    if totalSlurm > int(Defaults.ntsMaxNodeMemoryGB):
        cappedRatio = math.floor(((int(Defaults.ntsMaxNodeMemoryGB) - int(Defaults.memoryBuffer)) / cpus) * 10.0) / 10.0
        if cappedRatio <= currentRatio + 1e-6:
            return None
        stepped = cappedRatio
    return cpus, float(stepped)


def EscalateOrcaMemory(cpus: int, currentRatio: float, memPerIJPairMB: float | None = None,
                       memAvailableMB: float | None = None,
                       currentWallTime: str | None = None,
                       isDlpno: bool = True) -> tuple[int, float, str | None] | None:
    """Compute (newCpus, newMemoryRatio, newWallTime) after ORCA MemPerIJPair or SLURM OOM within node limits.

    Enforces ORCA DLPNO +20% Slurm memory overhead (`SlurmMemoryGB <= ntsMaxNodeMemoryGB`), scaling down
    power-of-2 CPU counts (`>= ntsMinCpus`) and stepping up walltime if cores decrease. Returns None when even
    `ntsMinCpus` cannot fit within `ntsMaxNodeMemoryGB`.
    """
    from .fileops import SlurmMemoryGB
    if cpus < 1 or currentRatio <= 0:
        return None
    currentMB = currentRatio * 1000.0
    if memPerIJPairMB is not None and memAvailableMB is not None:
        shortfall = max(0.0, memPerIJPairMB - memAvailableMB)
        neededMB = (currentMB + shortfall) * 1.15
    else:
        neededMB = currentMB * 1.5

    newRatio = float(max(math.ceil(neededMB / 1000.0), math.ceil(currentRatio) + 1))
    minCpus = max(1, int(Defaults.ntsMinCpus))
    maxNodeGB = int(Defaults.ntsMaxNodeMemoryGB)

    newCpus = cpus
    while newCpus >= minCpus * 2 and SlurmMemoryGB(newCpus * newRatio, Defaults.orcaExtension, isDlpno=isDlpno) > maxNodeGB:
        newCpus //= 2

    if SlurmMemoryGB(newCpus * newRatio, Defaults.orcaExtension, isDlpno=isDlpno) > maxNodeGB:
        return None

    newWallTime = currentWallTime
    if newCpus < cpus:
        bumped = NextWallTime(currentWallTime)
        if bumped is not None:
            newWallTime = bumped

    return newCpus, newRatio, newWallTime


# ─── Pure Route & Extra-Block Mutators ────────────────────────────────────────

def MutateRouteForScf(route: str, program: str, atomCount: int = 0) -> tuple[str, str, str] | None:
    """Escalate SCF convergence without altering functional, basis, solvation, charge, or multiplicity.

    Returns `(newRoute, extraOrcaBlock, stepLabel)` or `None` when the SCF ladder is exhausted.
    """
    tokens = route.split()
    if program == Defaults.orcaExtension:
        hasSlowConv = any(tok.lower() == "slowconv" for tok in tokens)
        if hasSlowConv:
            return None
        newTokens = list(tokens) + ["SlowConv"]
        block = "%scf\n    MaxIter 500\nend\n"
        return " ".join(newTokens), block, "SlowConv + MaxIter 500"

    if program != Defaults.gaussianExtension:
        return None

    scfIdx = _KeywordAt(tokens, "scf")
    existing = {opt.lower() for opt in (_KeywordOptions(tokens[scfIdx]) if scfIdx is not None else [])}

    if "novaracc" not in existing and atomCount <= 150:
        newTokens = _SetKeywordOption(tokens, "scf", ["NoVarAcc"])
        return " ".join(newTokens), "", "SCF=NoVarAcc"
    if "noincfock" not in existing:
        newTokens = _SetKeywordOption(tokens, "scf", ["NoIncFock"])
        return " ".join(newTokens), "", "SCF=NoIncFock"
    if "xqc" not in existing and "yqc" not in existing:
        newTokens = _SetKeywordOption(tokens, "scf", ["XQC", "MaxConventionalCycles=128"],
                                      removePrefixes=("maxconventionalcycles",))
        return " ".join(newTokens), "", "SCF=(XQC,MaxConventionalCycles=128)"
    return None


def InjectOrcaScfMaxIter(inputText: str, maxIter: int = 500) -> str:
    """Insert or bump `%scf MaxIter N end` in an ORCA input snippet cleanly."""
    match = _ORCA_SCF_BLOCK_RE.search(inputText)
    if match is None:
        return inputText.rstrip() + f"\n%scf\n    MaxIter {maxIter}\nend\n"
    body = match.group(2)
    if _ORCA_MAXITER_RE.search(body):
        return inputText
    patched = match.group(1) + body.rstrip() + f"\n    MaxIter {maxIter}\n" + match.group(3)
    return inputText[:match.start()] + patched + inputText[match.end():]


def MutateRouteForInternalCoord(route: str, atomCount: int = 0) -> tuple[str, str] | None:
    """Recover from Gaussian L103 internal-coordinate failure via `opt=(cartesian,...)` or `opt=(gic,maxstep=10)`."""
    tokens = route.split()
    optIdx = _KeywordAt(tokens, "opt")
    existing = {opt.lower() for opt in (_KeywordOptions(tokens[optIdx]) if optIdx is not None else [])}
    if atomCount > 100:
        if "gic" in existing:
            return None
        newTokens = _SetKeywordOption(tokens, "opt", ["gic", "maxstep=10"], removePrefixes=("maxstep",))
        return " ".join(newTokens), "opt=(gic,maxstep=10)"
    if "cartesian" in existing:
        return None
    newTokens = _SetKeywordOption(tokens, "opt", ["cartesian"])
    return " ".join(newTokens), "opt=(cartesian)"


def MutateRouteForOss(route: str) -> tuple[str, str] | None:
    """Ensure `guess=mix` and `stable=opt` are present on a Gaussian OSS route; None if both already present."""
    tokens = route.split()
    guessIdx = _KeywordAt(tokens, "guess")
    guessOpts = {opt.lower() for opt in (_KeywordOptions(tokens[guessIdx]) if guessIdx is not None else [])}
    stabIdx = _KeywordAt(tokens, "stable")
    stabOpts = {opt.lower() for opt in (_KeywordOptions(tokens[stabIdx]) if stabIdx is not None else [])}
    needsMix = "mix" not in guessOpts
    needsStab = stabIdx is None or ("opt" not in stabOpts and "xqc" not in stabOpts)
    if not needsMix and not needsStab:
        return None
    newTokens = list(tokens)
    added: list[str] = []
    if needsMix:
        newTokens = _SetKeywordOption(newTokens, "guess", ["mix"])
        added.append("guess=mix")
    if needsStab:
        newTokens = _SetKeywordOption(newTokens, "stable", ["opt"])
        added.append("stable=opt")
    return " ".join(newTokens), " + ".join(added)


def MutateRouteForTsCalcFc(route: str) -> str:
    """Upgrade `opt=ts` / `readfc` to `opt=(ts,calcfc,noeigen)` without stripping `nofreeze`."""
    tokens = route.split()
    newTokens = _SetKeywordOption(tokens, "opt", ["ts", "calcfc", "noeigen"],
                                  removePrefixes=("readfc", "rcfc"))
    return " ".join(newTokens)


# ─── Normal-Mode Coordinate Manipulation (cclib) & Eigenvector Matching ───────

def DisplaceAlongImaginaryModes(outputPath: Path, modeIndices: list[int],
                                scale: float = 0.25) -> tuple[list[str], str]:
    """Displace final Cartesian coordinates along QC normal mode(s) read via `cclib`.

    Returns `(formattedCoordLines, '')` or `([], errorReason)`. Uses `cclib.io.ccread` so normal-mode eigenvectors
    come straight from Gaussian/ORCA without reimplementing frequency parsing.
    """
    if not modeIndices:
        return [], "no imaginary mode indices specified"
    if not Path(outputPath).is_file():
        return [], f"output file {outputPath} does not exist"
    try:
        import logging
        from cclib.io import ccread
        import numpy as np
    except ImportError as error:
        return [], f"missing dependency ({error})"

    try:
        data = ccread(str(outputPath), loglevel=logging.CRITICAL)
    except Exception as error:
        return [], f"cclib could not parse {Path(outputPath).name}: {error}"
    if data is None:
        return [], f"cclib returned no parsed data for {Path(outputPath).name}"

    atomnos = getattr(data, "atomnos", None)
    atomcoords = getattr(data, "atomcoords", None)
    vibdisps = getattr(data, "vibdisps", None)
    vibfreqs = getattr(data, "vibfreqs", None)
    if atomnos is None or atomcoords is None or vibdisps is None or vibfreqs is None:
        return [], f"{Path(outputPath).name} does not contain vibrational displacement vectors (vibdisps)"

    coords = np.array(atomcoords[-1], dtype=float)
    step = np.zeros_like(coords, dtype=float)
    for idx in modeIndices:
        if not (0 <= idx < len(vibdisps)):
            return [], f"mode index {idx} out of range for {len(vibdisps)} vibrations"
        if float(vibfreqs[idx]) >= 0:
            return [], f"mode index {idx} has non-imaginary frequency {vibfreqs[idx]}"
        step += np.array(vibdisps[idx], dtype=float)

    norms = np.linalg.norm(step, axis=1)
    maxNorm = float(np.max(norms)) if len(norms) else 0.0
    if maxNorm < 1e-8:
        return [], "imaginary mode displacement vector has zero magnitude"

    displaced = coords + (float(scale) / maxNorm) * step
    lines: list[str] = []
    for z, (x, y, zCoord) in zip(atomnos, displaced):
        symbol = ATOMIC_SYMBOLS.get(int(z), str(int(z)))
        lines.append(f" {symbol:<3s}  {x:14.8f}  {y:14.8f}  {zCoord:14.8f}\n")
    return lines, ""


def _ParseConstraintAtomSets(constraints: list[str]) -> list[set[int]]:
    sets: list[set[int]] = []
    for line in constraints:
        tokens = line.split()
        if not tokens:
            continue
        kind = tokens[0].upper()
        count = _CONSTRAINT_TOKENS.get(kind)
        if not count or len(tokens) < 1 + count:
            continue
        rawAtoms = tokens[1:1 + count]
        if all(tok.isdigit() for tok in rawAtoms):
            sets.append({int(tok) for tok in rawAtoms})
    return sets


def _EigenvectorAtomIndices(atomsField: list) -> set[int]:
    indices: set[int] = set()
    for item in atomsField:
        if isinstance(item, int):
            indices.add(item)
            continue
        m = _ATOM_INDEX_RE.search(str(item).strip())
        if m:
            indices.add(int(m.group(1)))
    return indices


def ConstraintsOverlapEigenvector(constraints: list[str], tsEigenvector: list[dict], topN: int = 5) -> bool:
    """Return True if leading `tsEigenvector` terms overlap any constrained coordinate in `constraints`.

    When `constraints` has no bond/angle/dihedral atom specs (`B`/`A`/`D`), returns True (nothing to verify against).
    """
    constrainedSets = _ParseConstraintAtomSets(constraints)
    if not constrainedSets:
        return True
    if not tsEigenvector:
        return False

    ranked = sorted(tsEigenvector, key=lambda item: abs(float(item.get("coefficient", 0.0))), reverse=True)
    for entry in ranked[:max(1, topN)]:
        evAtoms = _EigenvectorAtomIndices(entry.get("atoms", []))
        if not evAtoms:
            continue
        for cSet in constrainedSets:
            if cSet.issubset(evAtoms) or evAtoms.issubset(cSet) or len(cSet & evAtoms) >= 2:
                return True
    return False


def Main() -> None:
    """Self-test recover calculations and pure route mutators."""
    assert NextWallTime("24") == "72"
    assert NextWallTime("72") == "144"
    assert NextWallTime("144") is None

    assert EscalateGaussianMemory(16, 2.0) == (16, 4.0)
    assert EscalateOrcaMemory(16, 20.0, memPerIJPairMB=5181.7, memAvailableMB=-180361.6,
                              currentWallTime="24") == (4, 237.0, "72")

    scf1 = MutateRouteForScf("B3LYP/6-31G(d) opt freq", ".gjf", atomCount=30)
    assert scf1 is not None and "NoVarAcc" in scf1[0]
    scf2 = MutateRouteForScf(scf1[0], ".gjf", atomCount=30)
    assert scf2 is not None and "NoIncFock" in scf2[0]
    scf3 = MutateRouteForScf(scf2[0], ".gjf", atomCount=30)
    assert scf3 is not None and "XQC" in scf3[0]
    assert MutateRouteForScf(scf3[0], ".gjf", atomCount=30) is None

    l103Small = MutateRouteForInternalCoord("B3LYP/6-31G(d) opt=(ts,noeigen) freq", atomCount=40)
    assert l103Small is not None and "cartesian" in l103Small[0].lower() and "ts" in l103Small[0].lower()
    l103Large = MutateRouteForInternalCoord("B3LYP/6-31G(d) opt freq", atomCount=140)
    assert l103Large is not None and "gic" in l103Large[0].lower()

    oss = MutateRouteForOss("UB3LYP/6-31G(d) sp")
    assert oss is not None and "guess=mix" in oss[0].lower() and "stable=opt" in oss[0].lower()
    assert ConstraintsOverlapEigenvector(["B 1 4 F"], [{"coordinate": "Bond", "atoms": ["C1", "C4"], "coefficient": 0.8}])
    assert not ConstraintsOverlapEigenvector(["B 1 4 F"], [{"coordinate": "Bond", "atoms": ["C10", "C11"], "coefficient": 0.8}])
    print("Recovery helpers check: passed.")


if __name__ == "__main__":
    Main()
