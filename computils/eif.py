"""CompUtils Extended Input Format (.cueif): multi-species container, streaming multi-XYZ bookmark reader, and CREST extractor.

No Textual import and minimal internal dependencies so CLI, batch workflows, and dispatch stay fast and cycle-free.
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import regex

from .defaults import Defaults
from .elements import ATOMIC_SYMBOLS, ELEMENT_SET, ElectronProblem, NormalizeElement, Symbols
from .fileops  import CoordinateLines, HasContent, MapFile, fileCreation

CREST_CONFORMERS_FILE = "crest_conformers.xyz"
HARTREE_TO_KCAL = 627.5094740631

STRUCTURE_TYPES = {"intermediate": "Intermediate", "int": "Intermediate", "ts": "TS"}
SPIN_STATES = {"css": "css", "oss": "oss", "open": "open"}
_BOM_PREFIXES = (b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf")

_HEADER_RE = regex.compile(r"^===[ \t]*(.*?)[ \t]*===[ \t]*$")
_FIELD_RE = regex.compile(r"^([A-Za-z][A-Za-z0-9 _-]*?):(?:[ \t]*(.*))?$")
_INT_LINE_RE = regex.compile(r"^[+-]?\d+$")
_FLOAT_TOKEN_RE = regex.compile(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eEdD][-+]?\d+)?")
_UNSAFE_NAME_RE = regex.compile(r"[\s/\\:*?\"<>|\x00-\x1f]")
_NON_DIGIT_RE = regex.compile(r"\D+")
_TRAILING_FREEZE_RE = regex.compile(r"(?i)^([BAD]\s+(?:\d+\s+){1,3}\d+)(?:\s+[-+]?\d+(?:\.\d+)?)?\s+F$")
_CONSTRAINT_TAG_RE = regex.compile(r"(?i)^([BAD])\b(.*)$")
_BRACKET_GROUP_RE = regex.compile(r"\[([^:\]]+):([^\]]*)\]")
_OPT_FREQ_TOKEN_RE = regex.compile(r"(?i)(?:^|(?<=\s))(?:opt|freq)(?:=\([^)]*\)|=[^\s]+)?(?=\s|$)")

_SCALAR_KEYS = {
    "charge": "charge",
    "multiplicity": "multiplicity",
    "mult": "multiplicity",
    "spin": "spin",
    "smiles": "smiles",
    "structure type": "structureType",
    "type": "structureType",
    "method": "method",
    "skip crest": "skipCrest",
}
_BOOL_VALUES = {"true": True, "yes": True, "1": True, "on": True,
                "false": False, "no": False, "0": False, "off": False}
_BLOCK_KEYS = {"coordinates": "coordinates", "coords": "coordinates", "constraints": "constraints"}


@dataclass
class XyzFrame:
    """One XYZ geometry frame streamed from a concatenated multi-XYZ file."""
    index:       int
    atoms:       int
    comment:     str
    coordinates: list[str]


@dataclass
class ExtendedInputEntry:
    """One species block in a .cueif file."""
    name:          str
    charge:        int | None = None
    multiplicity:  int | None = None
    spin:          str        = ""
    smiles:        str        = ""
    structureType: str         = "Intermediate"
    method:        str         = ""
    skipCrest:     bool | None = None
    coordinates:   list[str]   = field(default_factory=list)
    constraints:   list[str]   = field(default_factory=list)
    lineNumber:    int         = 0


def _NormalizeCoordRow(rawLine: str) -> tuple[str, str, str, str] | None:
    fields = rawLine.split()
    if len(fields) < 4:
        return None
    token, xs, ys, zs = fields[0], fields[1], fields[2], fields[3]
    if _INT_LINE_RE.fullmatch(token):
        symbol = ATOMIC_SYMBOLS.get(int(token), "")
    else:
        symbol = NormalizeElement(token)
    if symbol not in ELEMENT_SET:
        return None
    try:
        float(xs)
        float(ys)
        float(zs)
    except ValueError:
        return None
    return symbol, xs, ys, zs


def IterXyzFrames(data) -> Iterator[XyzFrame]:
    """Stream concatenated XYZ frames from an mmap/binary buffer using integer '# atoms' lines as bookmarks."""
    data.seek(0)
    frameIndex = 0
    while True:
        rawCount = data.readline()
        if not rawCount:
            break
        countText = rawCount.decode("utf-8", errors="replace").strip()
        if not countText:
            continue
        frameIndex += 1
        if not _INT_LINE_RE.fullmatch(countText):
            raise ValueError(f"Frame {frameIndex}: expected integer atom count line, got {countText!r}")
        atoms = int(countText)
        if atoms < 1:
            raise ValueError(f"Frame {frameIndex}: atom count must be >= 1 (got {atoms})")
        rawComment = data.readline()
        if not rawComment:
            raise ValueError(f"Frame {frameIndex}: unexpected EOF reading comment line")
        comment = rawComment.decode("utf-8", errors="replace").rstrip("\r\n")
        symbols, xs, ys, zs = [], [], [], []
        for rowNum in range(1, atoms + 1):
            rawAtom = data.readline()
            if not rawAtom:
                raise ValueError(f"Frame {frameIndex}: truncated geometry at atom {rowNum}/{atoms}")
            rowText = rawAtom.decode("utf-8", errors="replace").strip()
            parsed = _NormalizeCoordRow(rowText)
            if parsed is None:
                raise ValueError(f"Frame {frameIndex}, atom {rowNum}: invalid XYZ row {rowText!r}")
            sym, x, y, z = parsed
            symbols.append(sym)
            xs.append(x)
            ys.append(y)
            zs.append(z)
        yield XyzFrame(frameIndex, atoms, comment, CoordinateLines(symbols, xs, ys, zs))


def FrameEnergyHartree(comment: str) -> float | None:
    """Extract the first float energy token from an XYZ frame comment line (or None)."""
    match = _FLOAT_TOKEN_RE.search(comment or "")
    if match is None:
        return None
    try:
        return float(match.group(0).replace("D", "e").replace("d", "e"))
    except ValueError:
        return None


def _ParseCoordinateBlock(rawLines: list[tuple[int, str]], entryName: str) -> tuple[list[str], list[str]]:
    nonEmpty = [(ln, txt) for ln, txt in rawLines if txt.strip() and not txt.strip().startswith("#")]
    if len(nonEmpty) >= 2 and _INT_LINE_RE.fullmatch(nonEmpty[0][1].strip()):
        declared = int(nonEmpty[0][1].strip())
        if declared == len(nonEmpty) - 2:
            nonEmpty = nonEmpty[2:]
    symbols, xs, ys, zs, problems = [], [], [], [], []
    for ln, txt in nonEmpty:
        parsed = _NormalizeCoordRow(txt.strip())
        if parsed is None:
            problems.append(f"Line {ln} ({entryName}): invalid coordinate row {txt.strip()!r}.")
            continue
        sym, x, y, z = parsed
        symbols.append(sym)
        xs.append(x)
        ys.append(y)
        zs.append(z)
    return CoordinateLines(symbols, xs, ys, zs), problems


def ValidateEntries(entries: list[ExtendedInputEntry]) -> list[str]:
    """Validate parsed .cueif entries for unique safe names, geometry/SMILES presence, charge/mult, and electrons."""
    problems: list[str] = []
    seenNames: set[str] = set()
    for entry in entries:
        loc = f"Line {entry.lineNumber} ({entry.name or '<unnamed>'})" if entry.lineNumber else (entry.name or "<unnamed>")
        if not entry.name:
            problems.append(f"{loc}: entry name cannot be empty.")
        elif _UNSAFE_NAME_RE.search(entry.name):
            problems.append(f"{loc}: name {entry.name!r} cannot contain spaces, slashes, or control characters.")
        elif entry.name in seenNames:
            problems.append(f"{loc}: duplicate species name {entry.name!r}.")
        seenNames.add(entry.name)

        if not entry.coordinates and not entry.smiles:
            problems.append(f"{loc}: must provide either Coordinates or SMILES.")
        if entry.coordinates:
            if entry.charge is None:
                problems.append(f"{loc}: Charge is required when Coordinates are provided.")
            if entry.multiplicity is None:
                problems.append(f"{loc}: Multiplicity is required when Coordinates are provided.")
        if entry.multiplicity is not None and entry.multiplicity < 1:
            problems.append(f"{loc}: Multiplicity must be >= 1 (got {entry.multiplicity}).")
        if entry.structureType not in ("Intermediate", "TS"):
            problems.append(f"{loc}: Structure Type must be 'Intermediate' or 'TS' (got {entry.structureType!r}).")
        if entry.spin and entry.spin not in ("css", "oss", "open"):
            problems.append(f"{loc}: Spin must be 'css', 'oss', or 'open' (got {entry.spin!r}).")
        if entry.multiplicity is not None and entry.spin:
            if entry.multiplicity == 1 and entry.spin == "open":
                problems.append(f"{loc}: Spin 'open' requires Multiplicity > 1.")
            elif entry.multiplicity > 1 and entry.spin in ("css", "oss"):
                problems.append(f"{loc}: Spin {entry.spin!r} only applies to singlet multiplicity (1).")
        if entry.coordinates and entry.charge is not None and entry.multiplicity is not None and entry.multiplicity >= 1:
            elecProblem = ElectronProblem(entry.coordinates, entry.charge, entry.multiplicity)
            if elecProblem:
                problems.append(f"{loc}: {elecProblem}.")
    return problems


def ParseEif(text: str, validate: bool = True) -> tuple[list[ExtendedInputEntry], list[str]]:
    """Parse a .cueif string into (entries, problems)."""
    if text.startswith("\ufeff"):
        return [], ["File starts with a UTF-8 BOM (Antigravity/CompUtils requires UTF-8 without BOM)."]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    entries: list[ExtendedInputEntry] = []
    problems: list[str] = []

    current: ExtendedInputEntry | None = None
    seenFields: set[str] = set()
    activeBlock: str = ""
    coordBuffer: list[tuple[int, str]] = []
    constraintBuffer: list[str] = []

    def _FlushCurrent() -> None:
        nonlocal current, coordBuffer, constraintBuffer, activeBlock, seenFields
        if current is None:
            return
        if coordBuffer:
            coords, coordErrs = _ParseCoordinateBlock(coordBuffer, current.name)
            current.coordinates = coords
            problems.extend(coordErrs)
        if constraintBuffer:
            current.constraints = list(constraintBuffer)
        entries.append(current)
        current = None
        seenFields = set()
        activeBlock = ""
        coordBuffer = []
        constraintBuffer = []

    for lineNo, rawLine in enumerate(lines, 1):
        stripped = rawLine.strip()
        if activeBlock and rawLine[:1] in (" ", "\t"):
            if not stripped:
                continue
            if activeBlock == "coordinates":
                coordBuffer.append((lineNo, rawLine))
            elif not stripped.startswith("#"):
                constraintBuffer.append(stripped)
            continue

        if not stripped:
            continue
        if stripped.startswith("#"):
            activeBlock = ""
            continue

        headerMatch = _HEADER_RE.fullmatch(stripped)
        if headerMatch is not None:
            _FlushCurrent()
            name = headerMatch.group(1).strip()
            current = ExtendedInputEntry(name=name, lineNumber=lineNo)
            continue

        if current is None:
            problems.append(f"Line {lineNo}: expected '=== Name ===' header before {stripped!r}.")
            continue

        fieldMatch = _FIELD_RE.fullmatch(stripped)
        if fieldMatch is None:
            problems.append(f"Line {lineNo} ({current.name}): invalid line {stripped!r} (expected 'Key: Value').")
            activeBlock = ""
            continue

        rawKey = fieldMatch.group(1).strip().lower()
        valText = (fieldMatch.group(2) or "").strip()

        if rawKey in _BLOCK_KEYS:
            blockKind = _BLOCK_KEYS[rawKey]
            if blockKind in seenFields:
                problems.append(f"Line {lineNo} ({current.name}): duplicate '{fieldMatch.group(1).strip()}' block.")
                activeBlock = ""
                continue
            seenFields.add(blockKind)
            activeBlock = blockKind
            if valText:
                if blockKind == "coordinates":
                    coordBuffer.append((lineNo, valText))
                elif not valText.startswith("#"):
                    constraintBuffer.append(valText)
            continue

        activeBlock = ""
        if rawKey not in _SCALAR_KEYS:
            problems.append(f"Line {lineNo} ({current.name}): unknown field {fieldMatch.group(1).strip()!r}.")
            continue
        canon = _SCALAR_KEYS[rawKey]
        if canon in seenFields:
            problems.append(f"Line {lineNo} ({current.name}): duplicate '{canon}' field.")
            continue
        seenFields.add(canon)

        if canon in ("charge", "multiplicity"):
            if not _INT_LINE_RE.fullmatch(valText):
                problems.append(f"Line {lineNo} ({current.name}): {canon} must be an integer (got {valText!r}).")
                continue
            setattr(current, canon, int(valText))
        elif canon == "spin":
            norm = SPIN_STATES.get(valText.lower())
            if norm is None:
                problems.append(f"Line {lineNo} ({current.name}): invalid Spin {valText!r} (use css, oss, or open).")
                continue
            current.spin = norm
        elif canon == "structureType":
            norm = STRUCTURE_TYPES.get(valText.lower())
            if norm is None:
                problems.append(f"Line {lineNo} ({current.name}): invalid Structure Type {valText!r} "
                                f"(use Intermediate or TS).")
                continue
            current.structureType = norm
        elif canon == "smiles":
            if not valText:
                problems.append(f"Line {lineNo} ({current.name}): SMILES cannot be empty.")
                continue
            current.smiles = valText
        elif canon == "method":
            current.method = valText
        elif canon == "skipCrest":
            flag = _BOOL_VALUES.get(valText.lower())
            if flag is None:
                problems.append(f"Line {lineNo} ({current.name}): Skip CREST must be true/false or yes/no (got {valText!r}).")
                continue
            current.skipCrest = flag

    _FlushCurrent()
    if not entries and not problems:
        problems.append("No '=== Name ===' species entries found.")
    if validate:
        problems.extend(ValidateEntries(entries))
    return entries, problems


def ReadEif(path: Path, validate: bool = True) -> tuple[list[ExtendedInputEntry], list[str]]:
    """Read and validate a .cueif file strictly as UTF-8 without BOM."""
    p = Path(path)
    if not p.is_file():
        return [], [f"File not found: {p}"]
    try:
        raw = p.read_bytes()
    except OSError as error:
        return [], [f"Could not read {p}: {error}"]
    if not raw:
        return [], [f"Empty file: {p}"]
    if raw.startswith(_BOM_PREFIXES):
        return [], [f"{p.name} starts with a byte-order mark (BOM); save as UTF-8 without BOM."]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        return [], [f"{p.name} is not valid UTF-8: {error}"]
    return ParseEif(text, validate=validate)


def FormatEif(entries: list[ExtendedInputEntry], headerComment: str = "") -> str:
    """Serialize ExtendedInputEntry objects to canonical UTF-8/LF .cueif text."""
    lines: list[str] = []
    if headerComment.strip():
        for commentLine in headerComment.strip().splitlines():
            lines.append(commentLine if commentLine.lstrip().startswith("#") else f"# {commentLine}")
        lines.append("")

    for idx, entry in enumerate(entries):
        if idx > 0:
            lines.append("")
        lines.append(f"=== {entry.name} ===")
        if entry.charge is not None:
            lines.append(f"Charge: {entry.charge}")
        if entry.multiplicity is not None:
            lines.append(f"Multiplicity: {entry.multiplicity}")
        if entry.spin:
            lines.append(f"Spin: {entry.spin}")
        if entry.smiles:
            lines.append(f"SMILES: {entry.smiles}")
        if entry.structureType:
            lines.append(f"Structure Type: {entry.structureType}")
        if entry.method:
            lines.append(f"Method: {entry.method}")
        if entry.skipCrest is not None:
            lines.append(f"Skip CREST: {'true' if entry.skipCrest else 'false'}")
        if entry.coordinates:
            lines.append("Coordinates:")
            for row in entry.coordinates:
                lines.append(f"  {row.strip()}")
        if entry.constraints:
            lines.append("Constraints:")
            for row in entry.constraints:
                if row.strip():
                    lines.append(f"  {row.strip()}")
    return "\n".join(lines) + "\n"


def WriteEif(entries: list[ExtendedInputEntry], path: Path, headerComment: str = "") -> Path:
    """Atomically write .cueif text in UTF-8 without BOM and LF endings."""
    dest = Path(path).expanduser().resolve()
    text = FormatEif(entries, headerComment=headerComment)
    tmp = dest.with_name(dest.name + ".tmp")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, dest)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return dest


# ─── Constraint & Method Translation Helpers ──────────────────────────

def CrestRecordsToConstraintLines(records: list[dict]) -> list[str]:
    """Convert crest.ConstraintRecords dicts into canonical .cueif constraint lines."""
    letterMap = {"Bond": "B", "Angle": "A", "Dihedral": "D"}
    lines: list[str] = []
    for record in records:
        coord = record.get("coordinate", "")
        atoms = record.get("atoms", [])
        action = record.get("action", "")
        if coord in letterMap:
            numbers = [_NON_DIGIT_RE.sub("", atom) for atom in atoms]
            if all(numbers):
                lines.append(f"{letterMap[coord]} {' '.join(numbers)} F")
        elif coord == "Atoms":
            numbers = [_NON_DIGIT_RE.sub("", atom) for atom in atoms]
            if any(numbers):
                prefix = "fix" if action == "Fixed" else "atoms"
                lines.append(f"{prefix} {' '.join(n for n in numbers if n)}")
        elif coord == "Elements" and atoms:
            lines.append(f"elements {','.join(atoms)}")
    return lines


def ConstraintsForModRed(lines: list[str]) -> list[str]:
    """Translate .cueif constraint lines into Gaussian Opt=ModRedundant lines."""
    modred: list[str] = []
    for raw in lines:
        line = " ".join(raw.split())
        if not line or line.startswith("#"):
            continue
        if _CONSTRAINT_TAG_RE.match(line) is None:
            continue
        tokens = line.split()
        kind = tokens[0].upper()
        n = {"B": 2, "A": 3, "D": 4}[kind]
        tail = tokens[1 + n:]
        if len(tokens) >= 1 + n and all(tok.isdigit() for tok in tokens[1:1 + n]) and (
            not tail
            or tail == ["F"] or tail == ["f"]
            or (len(tail) == 1 and _FLOAT_TOKEN_RE.fullmatch(tail[0]))
            or (len(tail) == 2 and _FLOAT_TOKEN_RE.fullmatch(tail[0]) and tail[1].upper() == "F")
        ):
            modred.append(f"{kind} {' '.join(tokens[1:1 + n])} F")
        else:
            modred.append(line)
    return modred


def ConstraintsForCrest(lines: list[str]) -> list[str]:
    """Translate .cueif constraint lines into CREST ParseConstraints input lines (stripping ModRed trailing F)."""
    crestLines: list[str] = []
    for raw in lines:
        line = " ".join(raw.split())
        if not line or line.startswith("#"):
            continue
        stripped = _TRAILING_FREEZE_RE.sub(r"\1", line)
        crestLines.append(stripped)
    return crestLines


def ResolveEntryMethod(entry: ExtendedInputEntry, defaultMethod: str = "",
                       structureDefaults: dict[str, str] | None = None) -> str:
    """Open method-resolution stub: entry.method > structureType default > CLI/project default."""
    if entry.method:
        return entry.method
    if structureDefaults:
        chosen = structureDefaults.get(entry.structureType, "")
        if chosen:
            return chosen
    return defaultMethod


def ModRedToTsRoute(route: str) -> str:
    """Turn a single-stage Gaussian TS route into a 2-stage 'opt=modredundant -> TS' route string (Stage 2 keeps
    the original TS options and inherits nofreeze via jobs.ChainStage)."""
    from .catalog import STAGE_JOIN
    baseRoute = route.strip()

    def _CleanTokens(text: str) -> str:
        return " ".join(_OPT_FREQ_TOKEN_RE.sub("", text).split())

    def _StripBracket(match) -> str:
        selector, body = match.group(1), match.group(2)
        cleaned = _CleanTokens(body)
        return f"[{selector}: {cleaned}]" if cleaned else ""

    stage1 = _BRACKET_GROUP_RE.sub(_StripBracket, baseRoute)
    stage1 = _CleanTokens(stage1)
    stage1 = f"{stage1} opt=modredundant".strip() if stage1 else "opt=modredundant"
    return f"{stage1}{STAGE_JOIN}{baseRoute}"


# ─── Multi-XYZ & CREST Ensemble Extractors ────────────────────────────

def _FrameRelativeEnergyKcal(frame: XyzFrame, energyByRank: dict[int, float], refHartree: float | None) -> float | None:
    if frame.index in energyByRank:
        return energyByRank[frame.index]
    eh = FrameEnergyHartree(frame.comment)
    if eh is not None and refHartree is not None:
        return (eh - refHartree) * HARTREE_TO_KCAL
    return None


def FromMultiXyz(xyzPath: Path, *, charge: int | None = None, multiplicity: int | None = None,
                 top: int | None = None, ewin: float | None = None, baseName: str | None = None,
                 structureType: str = "Intermediate", spin: str = "", method: str = "",
                 constraints: list[str] | None = None,
                 conformerEnergies: list[dict] | None = None) -> tuple[list[ExtendedInputEntry], list[str]]:
    """Build ExtendedInputEntry objects by streaming a multi-frame XYZ (e.g., crest_conformers.xyz)."""
    xyzPath = Path(xyzPath)
    if not HasContent(xyzPath):
        return [], [f"Missing or empty coordinate file: {xyzPath}"]
    if top is not None and top < 1:
        return [], [f"--top must be >= 1 (got {top})."]
    if ewin is not None and ewin < 0:
        return [], [f"--ewin must be >= 0 kcal/mol (got {ewin})."]
    normType = STRUCTURE_TYPES.get(structureType.lower())
    if normType is None:
        return [], [f"Invalid structureType {structureType!r} (expected Intermediate or TS)."]

    stem = (baseName or xyzPath.stem).strip()
    energyByRank = {
        int(row["conformer"]): float(row["energy"])
        for row in (conformerEnergies or [])
        if "conformer" in row and "energy" in row
    }
    entries: list[ExtendedInputEntry] = []
    refHartree: float | None = None
    missingEnergy = False

    with MapFile(xyzPath) as data:
        try:
            for frame in IterXyzFrames(data):
                if frame.index == 1:
                    refHartree = FrameEnergyHartree(frame.comment)
                if ewin is not None:
                    relKcal = _FrameRelativeEnergyKcal(frame, energyByRank, refHartree)
                    if relKcal is None:
                        missingEnergy = True
                        continue
                    if relKcal > ewin:
                        continue
                entries.append(ExtendedInputEntry(
                    name=f"{stem}_conf{frame.index}",
                    charge=charge,
                    multiplicity=multiplicity,
                    spin=spin,
                    structureType=normType,
                    method=method,
                    coordinates=frame.coordinates,
                    constraints=list(constraints or []),
                ))
                if top is not None and len(entries) >= top:
                    break
        except ValueError as error:
            return [], [f"{xyzPath.name}: {error}"]

    if missingEnergy and not entries:
        return [], [f"{xyzPath.name}: --ewin requested, but no conformer energies were available."]
    if not entries:
        return [], [f"{xyzPath.name}: no conformers matched the selection criteria."]
    return entries, ValidateEntries(entries)


def _FindCrestConformers(outputPath: Path) -> Path | None:
    from .crest import ResultFolder
    candidates = [
        ResultFolder(outputPath) / CREST_CONFORMERS_FILE,
        outputPath.parent / fileCreation(outputPath.stem, "", Defaults.scratchFolderExtra) / CREST_CONFORMERS_FILE,
        outputPath.parent / CREST_CONFORMERS_FILE,
    ]
    for candidate in candidates:
        if HasContent(candidate):
            return candidate
    return None


def FromCrest(outputPath: Path, *, top: int | None = None, ewin: float | None = None,
              baseName: str | None = None, structureType: str = "Intermediate",
              spin: str = "", method: str = "", charge: int | None = None,
              multiplicity: int | None = None, includeConstraints: bool = True) -> tuple[list[ExtendedInputEntry], list[str]]:
    """Create ExtendedInputEntry list from a CREST output (<name>_CREST.out + crest_conformers.xyz)."""
    from .crest import ConstraintRecords, CrestFacts, ExtractConstraintEcho
    outputPath = Path(outputPath)
    if not HasContent(outputPath):
        return [], [f"Missing or empty CREST output: {outputPath}"]

    with MapFile(outputPath) as data:
        facts = CrestFacts(data, outputPath, full=True)
        echo = ExtractConstraintEcho(data)

    effCharge = facts.get("charge") if charge is None else charge
    effMult = facts.get("multiplicity") if multiplicity is None else multiplicity
    if effCharge is None or effMult is None:
        return [], [f"{outputPath.name}: could not inherit Charge/Multiplicity from CREST output; specify explicitly."]

    xyzPath = _FindCrestConformers(outputPath)
    if xyzPath is None:
        return [], [f"{outputPath.name}: {CREST_CONFORMERS_FILE} not found next to output or in scratch folder."]

    constraints: list[str] = []
    if includeConstraints and echo:
        records, _ = ConstraintRecords(echo, Symbols(facts.get("coordinates", [])))
        constraints = CrestRecordsToConstraintLines(records)

    stem = baseName or outputPath.stem
    if baseName is None and Defaults.crestExtra and stem.endswith(Defaults.crestExtra):
        stem = stem[:-len(Defaults.crestExtra)]

    return FromMultiXyz(
        xyzPath,
        charge=int(effCharge),
        multiplicity=int(effMult),
        top=top,
        ewin=ewin,
        baseName=stem,
        structureType=structureType,
        spin=spin,
        method=method,
        constraints=constraints,
        conformerEnergies=facts.get("conformerEnergies"),
    )


# ─── Self-check (python -m computils.eif) ─────────────────────────────

def Main() -> int:
    import tempfile
    sample = [
        ExtendedInputEntry(
            name="test_conf1",
            charge=0,
            multiplicity=1,
            spin="css",
            structureType="Intermediate",
            coordinates=["C   0.000   0.000   0.000\n", "O   1.200   0.000   0.000\n"],
            constraints=["B 1 2 F"],
        ),
        ExtendedInputEntry(
            name="test_smiles",
            smiles="CCO",
            structureType="TS",
            method="m062x-ts",
        ),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        tmpDir = Path(tmp)
        eifPath = WriteEif(sample, tmpDir / "batch.cueif", headerComment="Self-test batch")
        parsed, problems = ReadEif(eifPath)
        assert not problems and len(parsed) == 2, (problems, parsed)
        assert parsed[0].coordinates and parsed[0].constraints == ["B 1 2 F"]
        assert parsed[1].smiles == "CCO" and parsed[1].structureType == "TS"
        assert ConstraintsForModRed(["B 1 2 1.50 F", "atoms 1 2"]) == ["B 1 2 F"]
        assert ConstraintsForCrest(["B 1 2 F", "atoms 1 2"]) == ["B 1 2", "atoms 1 2"]
        assert CrestRecordsToConstraintLines([{"coordinate": "Bond", "atoms": ["C1", "O2"], "action": "Constrained"}]) == ["B 1 2 F"]
        assert ResolveEntryMethod(parsed[1], defaultMethod="b3lyp") == "m062x-ts"
        assert ResolveEntryMethod(parsed[0], defaultMethod="b3lyp", structureDefaults={"Intermediate": "m062x"}) == "m062x"
        stagedRoute = ModRedToTsRoute("B3LYP/6-31G(d) opt=(ts,calcfc,noeigen) freq [metal: freq=noraman]")
        assert "opt=modredundant" in stagedRoute and " -> " in stagedRoute and "opt=(ts,calcfc,noeigen) freq" in stagedRoute, stagedRoute
        xyzPath = tmpDir / CREST_CONFORMERS_FILE
        xyzPath.write_text(
            "2\n-10.0000\nC 0.0 0.0 0.0\nO 1.2 0.0 0.0\n"
            "2\n-9.9980\nC 0.0 0.0 0.0\nO 1.21 0.0 0.0\n",
            encoding="utf-8",
            newline="\n",
        )
        fromXyz, errs = FromMultiXyz(xyzPath, charge=0, multiplicity=1, top=1, ewin=2.0, baseName="mol")
        assert not errs and len(fromXyz) == 1 and fromXyz[0].name == "mol_conf1", (errs, fromXyz)
        crestOut = tmpDir / "mol_CREST.out"
        crestOut.write_text(
            "Version 3.0.1,\nCommand line input:\n> crest in.xyz --chrg 0 --uhf 0 --T 4\nCREST terminated normally.\n",
            encoding="utf-8", newline="\n",
        )
        fromCrest, cErrs = FromCrest(crestOut, top=2)
        assert not cErrs and len(fromCrest) == 2 and fromCrest[1].name == "mol_conf2", (cErrs, fromCrest)
    print("Extended input format check: passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(Main())
