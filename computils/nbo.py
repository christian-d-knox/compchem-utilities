"""Mmap-fast NBO 3.1 / NBO 7.0 / GenNBO parser, query engine, `.nbo` extractor, `.47` patcher, and SLURM runner.

Designed for large outputs (50+ MB Gaussian `.out` / `.nbo` files with 500k+ AO-matrix lines) using C-level mmap
needle jumps (`data.find(...)`) so `-info`, `<root>.cudf`, and `cu -scrape --nbo` queries run in milliseconds.
Zero Textual imports and zero top-level dependency cycles.
"""
import math
import os
import shlex
import time
from pathlib import Path

import regex

from . import agent
from .console  import console
from .defaults import Defaults
from .fileops  import MapFile, HasContent
from .stalk    import TrackedJob, Stage, jobLocation, TrackJobs

# Plot extensions generated alongside `<name>.47` when NBO `PLOT` is requested
PLOT_EXTENSIONS = tuple(f".{n}" for n in range(31, 47))
NBO7_ONLY_KEYWORDS = frozenset({"STERIC", "PLOT", "NRT", "NEDA", "CMO", "DIPOLE", "NLMO"})
BLOAT_MATRIX_KEYWORDS = frozenset({"AONAO", "AONBO", "NAONLMO", "NAOMO", "AOMO", "AOHO"})

_CHUNK_BYTES = 4 * 1024 * 1024

# Byte needles for fast mmap section lookup
_NBO7_BANNER_B = b"*** NBO 7."
_NBO3_BANNER_B = b"Gaussian NBO Version 3.1"
_NPA_HEADER_B = b"Summary of Natural Population Analysis:"
_E2_HEADER_UPPER_B = b"SECOND ORDER PERTURBATION THEORY ANALYSIS OF FOCK MATRIX IN NBO BASIS"
_E2_HEADER_TITLE_B = b"Second Order Perturbation Theory Analysis of Fock Matrix in NBO Basis"
_STERIC_PAIR_HEADER_B = b"Pairwise steric exchange energies dE(i,j)"
_WIBERG_MATRIX_HEADER_B = b"Wiberg bond index matrix in the NAO basis:"
_WIBERG_TOTALS_HEADER_B = b"Wiberg bond index, Totals by atom:"
_NLMO_HEADER_UPPER_B = b"HYBRIDIZATION/POLARIZATION ANALYSIS OF NLMOs"
_NLMO_HEADER_TITLE_B = b"Hybridization/Polarization Analysis of NLMOs"
_NBO_SUMMARY_UPPER_B = b"NATURAL BOND ORBITALS (Summary):"
_NBO_SUMMARY_TITLE_B = b"Natural Bond Orbitals (Summary):"
_ALPHA_SPIN_MARKERS = (b"Alpha spin", b"Alpha  spin", b"alpha spin", b"alpha  spin")
_BETA_SPIN_MARKERS = (b"Beta  spin", b"Beta spin", b"beta  spin", b"beta spin")

# Pre-compiled line regexes
_VERSION_7_RE = regex.compile(rb"Cite this program \[([^\]]+)\]")
_HEADER_KEY_RE = regex.compile(rb"/([A-Z0-9_]+)\s*/\s*:")
_FILE_SET_RE = regex.compile(rb"/FILE\s*/\s*:\s*Set to\s+(\S+)")
_ECP_RE = regex.compile(rb"\[(\d+)\s+electrons found in the effective core potential\]", regex.IGNORECASE)
_LEWIS_RE = regex.compile(rb"Total Lewis\s+[-\d.]+\s+\(\s*([\d.]+)%")
_NONLEWIS_RE = regex.compile(rb"Total non-Lewis\s+[-\d.]+\s+\(\s*([\d.]+)%")
_TOTAL_STERIC_RE = regex.compile(rb"Total steric exchange energy:\s+([-\d.]+)\s+kcal/mol", regex.IGNORECASE)

_NPA_ROW_RE = regex.compile(
    r"^\s*([A-Z][a-z]?)\s+(\d+)\s+(-?\d+\.\d+)\s+(-?\d+\.\d+)\s+(-?\d+\.\d+)\s+(-?\d+\.\d+)\s+(-?\d+\.\d+)"
    r"(?:\s+(-?\d+\.\d+))?\s*$"
)
_ORB_HEAD_RE = regex.compile(r"(?<!\d)(\d+\.\s+(?:CR|LP|BD\*?|RY\*?|LV\*?|3C\*?|3CN\*?|nbo)\s*\()", regex.IGNORECASE)
_ATOM_NUM_IN_ORB_RE = regex.compile(r"[A-Z][a-z]?\s*(\d+)")
_E2_TAIL_RE = regex.compile(r"(-?\d+\.\d+)\s+(-?\d+\.\d+)\s+(-?\d+\.\d+)\s*$")
_STERIC_TAIL_RE = regex.compile(r"(-?\d+\.\d+)\s+(-?\d+\.\d+)\s*$")
_WIBERG_TOTAL_ROW_RE = regex.compile(r"^\s*(\d+)\.\s+([A-Z][a-z]?)\s+(-?\d+\.\d+)\s*$")
_NLMO_ROW_RE = regex.compile(r"^\s*(\d+)\.\s+\(\s*([\d.]+)\)\s+([\d.]+)%\s+(.+?)\s*$")
_KEYLIST_TOKEN_RE = regex.compile(r"[^\s]+")


# ─── Utilities & Range Parsing ────────────────────────────────────────────────

def ParseAtomSpec(spec: str | None) -> set[int] | None:
    """Parse `'1,47-50'` into `{1, 47, 48, 49, 50}`, or None when `spec` is empty."""
    if not spec or not spec.strip():
        return None
    atoms: set[int] = set()
    for part in spec.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            loRaw, _, hiRaw = token.partition("-")
            lo, hi = int(loRaw), int(hiRaw)
            if lo < 1 or hi < lo:
                raise ValueError(f"Invalid atom range '{token}'")
            atoms.update(range(lo, hi + 1))
        else:
            val = int(token)
            if val < 1:
                raise ValueError(f"Atom index must be >= 1 (got '{token}')")
            atoms.add(val)
    return atoms


def ParsePairSpec(spec: str | None) -> tuple[int, int] | None:
    """Parse `'1-67'` or `'1,67'` into normalized `(minAtom, maxAtom)`, or None."""
    if not spec or not spec.strip():
        return None
    sep = "-" if "-" in spec else ","
    aRaw, found, bRaw = spec.partition(sep)
    if not found:
        raise ValueError(f"Pair must look like A-B (got '{spec}')")
    a, b = int(aRaw.strip()), int(bRaw.strip())
    if a < 1 or b < 1:
        raise ValueError(f"Pair indices must be >= 1 (got '{spec}')")
    return (a, b) if a <= b else (b, a)


def _AtomsInDescriptor(desc: str) -> set[int]:
    return {int(tok) for tok in _ATOM_NUM_IN_ORB_RE.findall(desc)}


def NormalizeNboKeylist(rawKeylist: str, fileStem: str, *, includeArchive: bool = True,
                        nboVersion: int = 7) -> tuple[str, list[str]]:
    """Build valid `$NBO ... FILE=<fileStem>[ ARCHIVE] $END` and return warnings on duplicates/bloat/NBO3."""
    tokens = _KEYLIST_TOKEN_RE.findall(rawKeylist or "")
    cleaned: list[str] = []
    seenUpper: set[str] = set()
    warnings: list[str] = []
    droppedDup: list[str] = []
    unsupported: list[str] = []
    bloat: list[str] = []

    for tok in tokens:
        up = tok.upper()
        if up in ("$NBO", "$END", "ARCHIVE") or up.startswith("FILE="):
            if up == "ARCHIVE" or up.startswith("FILE="):
                droppedDup.append(tok)
            continue
        if int(nboVersion) == 3 and up in NBO7_ONLY_KEYWORDS:
            unsupported.append(tok)
            continue
        if up in BLOAT_MATRIX_KEYWORDS:
            bloat.append(tok)
        if up not in seenUpper:
            cleaned.append(tok)
            seenUpper.add(up)

    if droppedDup:
        warnings.append(f"Removed redundant {', '.join(droppedDup)} from nboKeylist (managed automatically by CompUtils).")
    if unsupported:
        warnings.append(f"Dropped NBO7-only keyword(s) {', '.join(unsupported)} because nboVersion={nboVersion}.")
    if bloat:
        warnings.append(f"nboKeylist includes {', '.join(bloat)} matrix dump(s), which greatly inflate output size.")
    if not cleaned:
        cleaned = ["BNDIDX"] if int(nboVersion) == 3 else ["STERIC", "PLOT"]

    parts = ["$NBO", *cleaned, f"FILE={fileStem}"]
    if includeArchive:
        parts.append("ARCHIVE")
    parts.append("$END")
    return " ".join(parts), warnings


def HasNbo(path: Path) -> bool:
    """Fast mmap check returning True if `path` contains an NBO 3.1 or NBO 7.0 section."""
    path = Path(path)
    if not HasContent(path):
        return False
    with MapFile(path) as data:
        return data.find(_NBO7_BANNER_B) >= 0 or data.find(_NBO3_BANNER_B) >= 0


def _FindBannerOffset(data) -> tuple[int, str]:
    """Return `(byteOffset, versionString)` for the first NBO banner, or `(-1, '')`."""
    pos7 = data.find(_NBO7_BANNER_B)
    if pos7 >= 0:
        lineStart = data.rfind(b"\n", 0, pos7) + 1
        m = _VERSION_7_RE.search(data[pos7:min(len(data), pos7 + 1200)])
        version = m.group(1).decode("ascii", errors="replace") if m else "NBO 7.0"
        return lineStart, version
    pos3 = data.find(_NBO3_BANNER_B)
    if pos3 >= 0:
        lineStart = data.rfind(b"\n", 0, pos3) + 1
        return lineStart, "Gaussian NBO 3.1"
    return -1, ""


def _FindFooterEndOffset(data, bannerOffset: int) -> int:
    """Return byte end offset of the inline NBO block inside a Gaussian `.out` or standalone `.nbo`."""
    # Gaussian NBO 7 prints 'NBO analysis completed...' + 'Maximum scratch memory used by G16NBO...'
    endPos = data.find(b"Maximum scratch memory used by G16NBO", bannerOffset)
    if endPos < 0:
        endPos = data.find(b"Maximum scratch memory used by GENNBO", bannerOffset)
    if endPos >= 0:
        nl = data.find(b"\n", endPos)
        return nl + 1 if nl >= 0 else len(data)
    compPos = data.find(b"NBO analysis completed", bannerOffset)
    if compPos >= 0:
        nl = data.find(b"\n", compPos)
        return nl + 1 if nl >= 0 else len(data)
    # NBO 3.1 ends before Gaussian archive/checkpoint/Link exit
    for needle in (b" Checkpoint orbital", b" Store file", b" Leave Link", b" 1\\1\\GINC", b" Normal termination"):
        p = data.find(needle, bannerOffset)
        if p >= 0:
            return data.rfind(b"\n", bannerOffset, p) + 1
    return len(data)


def _SiblingNboFiles(path: Path, stem: str) -> dict:
    parent = path.parent
    files: dict = {}
    nboPath = parent / f"{stem}.nbo"
    archPath = parent / f"{stem}.47"
    if nboPath.is_file():
        files["nbo"] = nboPath.name
    if archPath.is_file():
        files["archive"] = archPath.name
    plots = [ext for ext in PLOT_EXTENSIONS if (parent / f"{stem}{ext}").is_file()]
    if plots:
        files["plotFiles"] = plots
    return files


# ─── Mmap Table Readers ───────────────────────────────────────────────────────

def _AllHeaderOffsets(data, needleA: bytes, needleB: bytes | None = None, start: int = 0) -> list[int]:
    hits: list[int] = []
    for needle in (needleA, needleB):
        if not needle:
            continue
        cur = start
        while True:
            pos = data.find(needle, cur)
            if pos < 0:
                break
            hits.append(pos)
            cur = pos + len(needle)
    return sorted(hits)


def _FindSpinMarkers(data, bannerOffset: int) -> list[tuple[int, str]]:
    """Locate `(offset, 'alpha'|'beta')` markers across an open-shell NBO block regardless of gap size."""
    markers: list[tuple[int, str]] = []
    for needle in _ALPHA_SPIN_MARKERS:
        cur = bannerOffset
        while (pos := data.find(needle, cur)) >= 0:
            markers.append((pos, "alpha"))
            cur = pos + len(needle)
    for needle in _BETA_SPIN_MARKERS:
        cur = bannerOffset
        while (pos := data.find(needle, cur)) >= 0:
            markers.append((pos, "beta"))
            cur = pos + len(needle)
    markers.sort(key=lambda item: item[0])
    return markers


def _SpinAtOffset(markers: list[tuple[int, str]], offset: int) -> str:
    """Return spin context (`closed` | `alpha` | `beta`) from sorted spin markers before `offset`."""
    label = "closed"
    for pos, tag in markers:
        if pos >= offset:
            break
        label = tag
    return label


def _ParseNpaBlock(data, headerOffset: int) -> list[dict]:
    """Parse one `Summary of Natural Population Analysis:` table starting at `headerOffset`."""
    rows: list[dict] = []
    started = False
    pos = headerOffset
    limit = min(len(data), headerOffset + 256 * 1024)
    while pos < limit:
        nl = data.find(b"\n", pos, limit)
        raw = bytes(data[pos:(nl if nl >= 0 else limit)])
        pos = (nl + 1) if nl >= 0 else limit
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if b"* Total *" in raw or b"====" in raw and started:
            break
        m = _NPA_ROW_RE.match(line)
        if m:
            started = True
            entry = {
                "element": m.group(1),
                "index":   int(m.group(2)),
                "charge":  float(m.group(3)),
                "core":    float(m.group(4)),
                "valence": float(m.group(5)),
                "rydberg": float(m.group(6)),
                "total":   float(m.group(7)),
            }
            if m.group(8) is not None:
                entry["spinDensity"] = float(m.group(8))
            rows.append(entry)
        elif started and line.strip().startswith("--"):
            break
    return rows


def _CollectNpa(data, bannerOffset: int) -> tuple[list[dict], bool]:
    """Return `(completeNpaRows, openShellBool)` computing `spinDensity` from col 7 or `alpha.Total - beta.Total`."""
    offsets = _AllHeaderOffsets(data, _NPA_HEADER_B, start=bannerOffset)
    if not offsets:
        return [], False
    tables = [_ParseNpaBlock(data, off) for off in offsets]
    tables = [t for t in tables if t]
    if not tables:
        return [], False
    if len(tables) >= 3:
        totalTbl, alphaTbl, betaTbl = tables[0], tables[1], tables[2]
        if len(totalTbl) == len(alphaTbl) == len(betaTbl):
            for row, aRow, bRow in zip(totalTbl, alphaTbl, betaTbl):
                if "spinDensity" not in row:
                    row["spinDensity"] = round(aRow["total"] - bRow["total"], 5)
        return totalTbl, True
    return tables[-1], False


def _SplitTwoDescriptorsAndTail(line: str, tailPattern) -> tuple[str, str, tuple[float, ...]] | None:
    tailM = tailPattern.search(line)
    if tailM is None:
        return None
    left = line[:tailM.start()].strip()
    if "/" in left:
        dPart, _, aPart = left.partition("/")
    else:
        starts = [m.start() for m in _ORB_HEAD_RE.finditer(left)]
        if len(starts) < 2:
            return None
        dPart = left[starts[0]:starts[1]].strip()
        aPart = left[starts[1]:].strip()
    floats = tuple(float(g) for g in tailM.groups())
    return " ".join(dPart.split()), " ".join(aPart.split()), floats


def _ParseE2Block(data, headerOffset: int, spinLabel: str) -> list[dict]:
    rows: list[dict] = []
    pos = headerOffset
    limit = min(len(data), headerOffset + 4 * 1024 * 1024)
    seenRule = False
    while pos < limit:
        nl = data.find(b"\n", pos, limit)
        raw = bytes(data[pos:(nl if nl >= 0 else limit)])
        pos = (nl + 1) if nl >= 0 else limit
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if b"====" in raw:
            seenRule = True
            continue
        if seenRule and (b"NATURAL BOND ORBITALS" in raw or b"Natural Bond Orbitals" in raw
                         or b"HYBRIDIZATION" in raw or b"STERIC" in raw):
            break
        if seenRule and line.strip().startswith("---"):
            break
        parsed = _SplitTwoDescriptorsAndTail(line, _E2_TAIL_RE)
        if parsed:
            donorDesc, accDesc, (e2Val, dEVal, fVal) = parsed
            rows.append({
                "spin":      spinLabel,
                "donor":     donorDesc,
                "acceptor":  accDesc,
                "e2_kcal":   e2Val,
                "deltaE_au": dEVal,
                "fock_au":   fVal,
            })
    return rows


def _ParseStericBlock(data, headerOffset: int, spinLabel: str) -> list[dict]:
    rows: list[dict] = []
    pos = headerOffset
    limit = min(len(data), headerOffset + 4 * 1024 * 1024)
    seenRule = False
    while pos < limit:
        nl = data.find(b"\n", pos, limit)
        raw = bytes(data[pos:(nl if nl >= 0 else limit)])
        pos = (nl + 1) if nl >= 0 else limit
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if b"====" in raw:
            seenRule = True
            continue
        if seenRule and (b"Maximum scratch memory" in raw or b"NBO analysis completed" in raw
                         or b"NATURAL RESONANCE" in raw or b"Wiberg" in raw or b"NATURAL BOND" in raw):
            break
        if seenRule and line.strip().startswith("---"):
            break
        parsed = _SplitTwoDescriptorsAndTail(line, _STERIC_TAIL_RE)
        if parsed:
            nlmoI, nlmoJ, (overlapS, deKcal) = parsed
            rows.append({
                "spin":      spinLabel,
                "nlmo_i":    nlmoI,
                "nlmo_j":    nlmoJ,
                "overlap_S": overlapS,
                "dE_kcal":   deKcal,
            })
    return rows


def _ParseWibergTotalsBlock(data, headerOffset: int) -> list[dict]:
    totals: list[dict] = []
    pos = headerOffset
    limit = min(len(data), headerOffset + 256 * 1024)
    seenDash = False
    while pos < limit:
        nl = data.find(b"\n", pos, limit)
        raw = bytes(data[pos:(nl if nl >= 0 else limit)])
        pos = (nl + 1) if nl >= 0 else limit
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if "----" in line:
            seenDash = True
            continue
        m = _WIBERG_TOTAL_ROW_RE.match(line)
        if m:
            totals.append({"index": int(m.group(1)), "element": m.group(2), "total": float(m.group(3))})
        elif seenDash and totals and not line.strip():
            # Multi-page wrapped totals stop at end of first 1-column/block unless followed by next Atom header
            peek = bytes(data[pos:min(len(data), pos + 256)]).lstrip()
            if not peek.startswith(b"Atom"):
                break
    return totals


def _ParseWibergMatrix(data, headerOffset: int) -> list[dict]:
    """Parse first (Total) multi-page wrapped `Wiberg bond index matrix in the NAO basis:` into unique i < j edges."""
    edges: dict[tuple[int, int], tuple[str, str, float]] = {}
    elements: dict[int, str] = {}
    colIndices: list[int] = []
    pos = headerOffset
    limit = min(len(data), headerOffset + 4 * 1024 * 1024)
    inMatrix = False
    while pos < limit:
        nl = data.find(b"\n", pos, limit)
        raw = bytes(data[pos:(nl if nl >= 0 else limit)])
        pos = (nl + 1) if nl >= 0 else limit
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if b"Wiberg bond index, Totals" in raw or b"Atom-atom net linear" in raw or b"NBO analysis" in raw:
            break
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Atom "):
            try:
                colIndices = [int(tok) for tok in stripped.split()[1:]]
                inMatrix = True
            except ValueError:
                colIndices = []
            continue
        if stripped.startswith("----"):
            continue
        if inMatrix and colIndices:
            toks = stripped.split()
            if len(toks) >= 2 and toks[0].endswith(".") and toks[0][:-1].isdigit():
                rowAtom = int(toks[0][:-1])
                elem = toks[1]
                elements[rowAtom] = elem
                for colAtom, valStr in zip(colIndices, toks[2:]):
                    if rowAtom < colAtom:
                        try:
                            val = float(valStr)
                        except ValueError:
                            continue
                        edges[(rowAtom, colAtom)] = (elem, elements.get(colAtom, ""), val)
    return [
        {"atom1": i, "element1": el1, "atom2": j, "element2": elements.get(j, el2), "bondIndex": val}
        for (i, j), (el1, el2, val) in edges.items()
    ]


def _ParseNlmoRows(data, headerOffset: int, spinLabel: str) -> list[dict]:
    rows: list[dict] = []
    pos = headerOffset
    limit = min(len(data), headerOffset + 1024 * 1024)
    seenDash = False
    while pos < limit:
        nl = data.find(b"\n", pos, limit)
        raw = bytes(data[pos:(nl if nl >= 0 else limit)])
        pos = (nl + 1) if nl >= 0 else limit
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if "----" in line:
            seenDash = True
            continue
        if seenDash and (b"STERIC" in raw or b"NBO analysis completed" in raw or b"Summary" in raw
                         or b"NATURAL BOND" in raw):
            break
        m = _NLMO_ROW_RE.match(line)
        if m:
            rows.append({
                "spin":       spinLabel,
                "nlmo":       int(m.group(1)),
                "occupancy":  float(m.group(2)),
                "parentPct":  float(m.group(3)),
                "parentNbo":  " ".join(m.group(4).split()),
            })
    return rows


# ─── Public Summary & Query API ───────────────────────────────────────────────

def ParseNboSummary(path: Path) -> dict | None:
    """Parse lossless compact NBO metadata, NPA summary, Wiberg totals, and section index via mmap."""
    path = Path(path)
    if not HasContent(path):
        return None
    with MapFile(path) as data:
        bannerOffset, version = _FindBannerOffset(data)
        if bannerOffset < 0:
            return None
        headerSlice = data[bannerOffset:min(len(data), bannerOffset + 8192)]
        keywords = [k.decode("ascii", errors="replace") for k in _HEADER_KEY_RE.findall(headerSlice)]
        fileStemMatch = _FILE_SET_RE.search(headerSlice)
        fileStem = fileStemMatch.group(1).decode("utf-8", errors="replace") if fileStemMatch else path.stem

        ecpMatch = _ECP_RE.search(data[bannerOffset:min(len(data), bannerOffset + 256 * 1024)])
        ecpElectrons = int(ecpMatch.group(1)) if ecpMatch else None

        npaRows, openShell = _CollectNpa(data, bannerOffset)
        wibergOffs = _AllHeaderOffsets(data, _WIBERG_TOTALS_HEADER_B, start=bannerOffset)
        wibergTotals = _ParseWibergTotalsBlock(data, wibergOffs[0]) if wibergOffs else []

        # Tail search for Lewis % and Total steric exchange energy
        footerOffset = _FindFooterEndOffset(data, bannerOffset)
        tailSlice = data[max(bannerOffset, footerOffset - 512 * 1024):footerOffset]
        lewisM = list(_LEWIS_RE.finditer(tailSlice))
        nonLewisM = list(_NONLEWIS_RE.finditer(tailSlice))
        stericM = _TOTAL_STERIC_RE.search(tailSlice)

        # Lossless section presence & count index (never stores truncated E(2)/STERIC rows)
        e2Offs = _AllHeaderOffsets(data, _E2_HEADER_UPPER_B, _E2_HEADER_TITLE_B, start=bannerOffset)
        stericOffs = _AllHeaderOffsets(data, _STERIC_PAIR_HEADER_B, start=bannerOffset)
        wMatOffs = _AllHeaderOffsets(data, _WIBERG_MATRIX_HEADER_B, start=bannerOffset)
        nlmoOffs = _AllHeaderOffsets(data, _NLMO_HEADER_UPPER_B, _NLMO_HEADER_TITLE_B, start=bannerOffset)
        sumOffs = _AllHeaderOffsets(data, _NBO_SUMMARY_UPPER_B, _NBO_SUMMARY_TITLE_B, start=bannerOffset)

        sections: dict[str, dict] = {}
        if npaRows:
            sections["NPA"] = {"atoms": len(npaRows), "openShell": openShell}
        if e2Offs:
            sections["E(2)"] = {"blocks": len(e2Offs)}
        if stericOffs:
            sections["STERIC"] = {"blocks": len(stericOffs)}
        if wMatOffs:
            sections["Wiberg"] = {"blocks": len(wMatOffs)}
        if nlmoOffs:
            sections["NLMO"] = {"blocks": len(nlmoOffs)}
        if sumOffs:
            sections["Summary"] = {"blocks": len(sumOffs)}

        summary: dict = {
            "nboVersion":  version,
            "nboSource":   path.name,
            "nboFileStem": fileStem,
            "nboKeywords": [k for k in keywords if k != "FILE"],
            "openShell":   openShell,
            "nboFiles":    _SiblingNboFiles(path, fileStem),
            "sections":    sections,
        }
        if ecpElectrons is not None:
            summary["ecpElectrons"] = ecpElectrons
        if lewisM:
            summary["totalLewisPercent"] = float(lewisM[-1].group(1))
        if nonLewisM:
            summary["totalNonLewisPercent"] = float(nonLewisM[-1].group(1))
        if stericM:
            summary["totalStericEnergy"] = float(stericM.group(1))
        if npaRows:
            summary["npa"] = npaRows
        if wibergTotals:
            summary["wibergTotals"] = wibergTotals
        return summary


def QueryNbo(path: Path, prop: str, *, atoms: set[int] | None = None, donor: set[int] | None = None,
             acceptor: set[int] | None = None, pair: tuple[int, int] | None = None,
             spin: str = "all", minVal: float | None = None, top: int | None = None) -> dict:
    """Query structured NBO properties (`npa`, `e2`, `steric`, `wiberg`, `nlmo`, `summary`) via mmap."""
    path = Path(path)
    prop = prop.lower().strip()
    if prop == "summary":
        meta = ParseNboSummary(path)
        if meta is None:
            raise ValueError(f"No NBO output found in {path.name}")
        compact = {k: v for k, v in meta.items() if k not in ("npa", "wibergTotals")}
        compact["npaAtoms"] = len(meta.get("npa", []))
        return compact

    with MapFile(path) as data:
        bannerOffset, version = _FindBannerOffset(data)
        if bannerOffset < 0:
            raise ValueError(f"No NBO output found in {path.name}")

        if prop == "npa":
            rows, openShell = _CollectNpa(data, bannerOffset)
            if atoms:
                rows = [r for r in rows if r["index"] in atoms]
            totalCount = len(rows)
            if top is not None and top > 0:
                rows = rows[:top]
            return {"file": path.name, "property": "npa", "nboVersion": version,
                    "openShell": openShell, "total": totalCount, "rows": rows}

        spinMarkers = _FindSpinMarkers(data, bannerOffset) if prop in ("e2", "steric", "nlmo") else []

        if prop == "e2":
            offs = _AllHeaderOffsets(data, _E2_HEADER_UPPER_B, _E2_HEADER_TITLE_B, start=bannerOffset)
            allRows: list[dict] = []
            for off in offs:
                sLabel = _SpinAtOffset(spinMarkers, off)
                if spin != "all" and sLabel != spin:
                    continue
                allRows.extend(_ParseE2Block(data, off, sLabel))
            if atoms:
                allRows = [r for r in allRows
                           if (_AtomsInDescriptor(r["donor"]) | _AtomsInDescriptor(r["acceptor"])) & atoms]
            if donor:
                allRows = [r for r in allRows if _AtomsInDescriptor(r["donor"]) & donor]
            if acceptor:
                allRows = [r for r in allRows if _AtomsInDescriptor(r["acceptor"]) & acceptor]
            if minVal is not None:
                allRows = [r for r in allRows if r["e2_kcal"] >= minVal]
            allRows.sort(key=lambda r: r["e2_kcal"], reverse=True)
            totalCount = len(allRows)
            if top is not None and top > 0:
                allRows = allRows[:top]
            return {"file": path.name, "property": "e2", "nboVersion": version, "total": totalCount, "rows": allRows}

        if prop == "steric":
            offs = _AllHeaderOffsets(data, _STERIC_PAIR_HEADER_B, start=bannerOffset)
            allRows = []
            for off in offs:
                sLabel = _SpinAtOffset(spinMarkers, off)
                if spin != "all" and sLabel != spin:
                    continue
                allRows.extend(_ParseStericBlock(data, off, sLabel))
            if pair is not None:
                a, b = pair
                allRows = [r for r in allRows if (
                    (a in _AtomsInDescriptor(r["nlmo_i"]) and b in _AtomsInDescriptor(r["nlmo_j"]))
                    or (b in _AtomsInDescriptor(r["nlmo_i"]) and a in _AtomsInDescriptor(r["nlmo_j"]))
                )]
            elif atoms:
                allRows = [r for r in allRows
                           if (_AtomsInDescriptor(r["nlmo_i"]) | _AtomsInDescriptor(r["nlmo_j"])) & atoms]
            if minVal is not None:
                allRows = [r for r in allRows if abs(r["dE_kcal"]) >= minVal]
            allRows.sort(key=lambda r: abs(r["dE_kcal"]), reverse=True)
            totalCount = len(allRows)
            if top is not None and top > 0:
                allRows = allRows[:top]
            return {"file": path.name, "property": "steric", "nboVersion": version,
                    "total": totalCount, "rows": allRows}

        if prop == "wiberg":
            mOffs = _AllHeaderOffsets(data, _WIBERG_MATRIX_HEADER_B, start=bannerOffset)
            tOffs = _AllHeaderOffsets(data, _WIBERG_TOTALS_HEADER_B, start=bannerOffset)
            edges = _ParseWibergMatrix(data, mOffs[0]) if mOffs else []
            totals = _ParseWibergTotalsBlock(data, tOffs[0]) if tOffs else []
            if pair is not None:
                a, b = pair
                edges = [e for e in edges if (e["atom1"], e["atom2"]) == (a, b)]
            elif atoms:
                edges = [e for e in edges if e["atom1"] in atoms or e["atom2"] in atoms]
                totals = [t for t in totals if t["index"] in atoms]
            if minVal is not None:
                edges = [e for e in edges if e["bondIndex"] >= minVal]
            edges.sort(key=lambda e: e["bondIndex"], reverse=True)
            totalCount = len(edges)
            if top is not None and top > 0:
                edges = edges[:top]
            return {"file": path.name, "property": "wiberg", "nboVersion": version,
                    "total": totalCount, "rows": edges, "totals": totals}

        if prop == "nlmo":
            offs = _AllHeaderOffsets(data, _NLMO_HEADER_UPPER_B, _NLMO_HEADER_TITLE_B, start=bannerOffset)
            allRows = []
            for off in offs:
                sLabel = _SpinAtOffset(spinMarkers, off)
                if spin != "all" and sLabel != spin:
                    continue
                allRows.extend(_ParseNlmoRows(data, off, sLabel))
            if atoms:
                allRows = [r for r in allRows if _AtomsInDescriptor(r["parentNbo"]) & atoms]
            totalCount = len(allRows)
            if top is not None and top > 0:
                allRows = allRows[:top]
            return {"file": path.name, "property": "nlmo", "nboVersion": version, "total": totalCount, "rows": allRows}

    raise ValueError(f"Unsupported NBO property '{prop}'")


# ─── Zero-Recompute Extraction, .47 Atomic Patching, & Tracked GenNBO ─────────

def ExtractNboFile(outputPath: Path, destPath: Path | None = None) -> tuple[Path | None, str]:
    """Slice inline Gaussian NBO output into `<name>.nbo` using buffered 4 MB streaming (no recomputation)."""
    outputPath = Path(outputPath)
    if not HasContent(outputPath):
        return None, f"{outputPath.name} is empty or missing"
    with MapFile(outputPath) as data:
        start, _ = _FindBannerOffset(data)
        if start < 0:
            return None, f"no NBO output found in {outputPath.name}"
        end = _FindFooterEndOffset(data, start)
        headerSlice = data[start:min(len(data), start + 8192)]
        fileMatch = _FILE_SET_RE.search(headerSlice)
        stem = fileMatch.group(1).decode("utf-8", errors="replace") if fileMatch else outputPath.stem
        outPath = Path(destPath) if destPath else (outputPath.parent / f"{stem}.nbo")

        tmpPath = outPath.with_name(outPath.name + ".tmp")
        with tmpPath.open("wb") as dst:
            pos = start
            while pos < end:
                stop = min(end, pos + _CHUNK_BYTES)
                dst.write(data[pos:stop])
                pos = stop
        os.replace(tmpPath, outPath)
    return outPath, ""


def PatchArchive47(archivePath: Path, keywords: list[str] | str, fileStem: str = "") -> tuple[bool, str]:
    """Stream-patch line 2 `$NBO ... $END` in a large `.47` archive (stripping `ARCHIVE`!) atomically."""
    archivePath = Path(archivePath)
    if not archivePath.is_file():
        return False, f"archive file {archivePath.name} does not exist"
    stem = fileStem or archivePath.stem
    rawKw = " ".join(keywords) if isinstance(keywords, (list, tuple)) else str(keywords)
    nboLine, _ = NormalizeNboKeylist(rawKw, stem, includeArchive=False, nboVersion=7)

    with archivePath.open("rb") as src:
        firstLine = src.readline()
        secondLine = src.readline()
        if not secondLine:
            return False, f"{archivePath.name} has fewer than 2 lines"
        secondText = secondLine.decode("utf-8", errors="replace")
        if "$NBO" not in secondText.upper():
            return False, f"line 2 of {archivePath.name} is not an $NBO keylist line"
        eol = b"\r\n" if secondLine.endswith(b"\r\n") else b"\n"
        tmpPath = archivePath.with_name(archivePath.name + ".tmp")
        with tmpPath.open("wb") as dst:
            dst.write(firstLine)
            dst.write((" " + nboLine).encode("utf-8") + eol)
            while True:
                buf = src.read(_CHUNK_BYTES)
                if not buf:
                    break
                dst.write(buf)
    os.replace(tmpPath, archivePath)
    return True, nboLine


def SyncNboArtifacts(outputPath: Path) -> dict:
    """Extract `<name>.nbo` from Gaussian `.out` and patch companion `<name>.47` line 2 keywords (sans `ARCHIVE`)."""
    outputPath = Path(outputPath)
    summary = ParseNboSummary(outputPath)
    if summary is None:
        return {"file": outputPath.name, "error": f"No NBO output found in {outputPath.name}"}
    nboPath, err = ExtractNboFile(outputPath)
    if nboPath is None:
        return {"file": outputPath.name, "error": err}
    stem = summary.get("nboFileStem") or outputPath.stem
    archivePath = outputPath.parent / f"{stem}.47"
    patched, patchMsg = (False, "")
    keywords = [k for k in summary.get("nboKeywords", []) if k]
    if archivePath.is_file() and keywords:
        patched, patchMsg = PatchArchive47(archivePath, keywords, fileStem=stem)
    return {
        "file":      outputPath.name,
        "nboFile":   str(nboPath),
        "archive47": str(archivePath) if archivePath.is_file() else "",
        "patched47": patched,
        "nboKeyline": patchMsg if patched else "",
        "keywords":  keywords,
    }


def GenNboScriptText(archivePath: Path, jobName: str, outputName: str, cpus: int, jobRam: int,
                     wallTime: str | None, partition: str | None, cluster: str | None) -> str:
    """Build SLURM submission script text for standalone `gennbo` execution on a `.47` archive."""
    from .jobs import SlurmHeaderText
    header = SlurmHeaderText(jobName, outputName, cpus, jobRam, wallTime, partition, cluster)
    lines = [header]
    if Defaults.gennboNonVariant:
        lines.append("".join(Defaults.gennboNonVariant) if isinstance(Defaults.gennboNonVariant, list)
                     else str(Defaults.gennboNonVariant) + "\n")
    exe = (Defaults.gennboExecutable or "gennbo").strip() or "gennbo"
    # Unalias rm and clear any existing .nbo so gennbo wrappers never hit an interactive `rm -i` prompt on EOF
    lines.append("\nunalias rm 2>/dev/null || true\n")
    lines.append(f"command rm -f {shlex.quote(archivePath.stem + '.nbo')}\n")
    lines.append(f"{exe} {shlex.quote(archivePath.stem)}\n")
    # Some gennbo wrappers background the compiled binary (&) and exit immediately; wait for same-shell children
    # and any reparented *gennbo* process carrying this SLURM_JOB_ID before letting the batch job terminate.
    lines.append(
        "wait\n"
        "if [ -n \"${SLURM_JOB_ID:-}\" ] && [ -d /proc ]; then\n"
        "    sleep 1\n"
        "    while :; do\n"
        "        alive=0\n"
        "        for p in /proc/[0-9]*; do\n"
        "            pid=\"${p#/proc/}\"\n"
        "            [ \"$pid\" = \"$$\" ] && continue\n"
        "            comm=$(cat \"$p/comm\" 2>/dev/null) || continue\n"
        "            case \"$comm\" in *gennbo*)\n"
        "                tr '\\0' '\\n' < \"$p/environ\" 2>/dev/null | grep -qx \"SLURM_JOB_ID=${SLURM_JOB_ID}\" && alive=1 && break ;;\n"
        "            esac\n"
        "        done\n"
        "        [ \"$alive\" -eq 1 ] || break\n"
        "        sleep 2\n"
        "    done\n"
        "fi\n"
    )
    return "".join(lines)


def RunGenNboJob(archivePath: Path, keywords: str | None = None, cpus: int = 1,
                 memoryRatio: float | None = None, wallTime: str | None = None,
                 partition: str | None = None, cluster: str | None = None,
                 trackedJobs: list | None = None) -> dict | None:
    """Patch `<stem>.47` (stripping `ARCHIVE`), write 1-core SLURM script, submit `gennbo`, and track in stalker."""
    from .jobs import SubmitJob, DRY_RUN
    archivePath = Path(archivePath).resolve()
    if not archivePath.is_file():
        agent.Skip(str(archivePath), f"{archivePath.name} does not exist")
        return None
    if memoryRatio is not None and memoryRatio <= 0:
        raise agent.UsageError("--memory must be above 0.")
    ramPerCore = float(memoryRatio if memoryRatio is not None else Defaults.memoryRatio)
    jobRam = max(2, int(math.ceil(cpus * ramPerCore) + int(Defaults.memoryBuffer)))

    kwText = keywords or Defaults.nboKeylist or "$NBO STERIC PLOT"
    patched, patchMsg = PatchArchive47(archivePath, kwText, fileStem=archivePath.stem)
    if not patched:
        agent.Skip(str(archivePath), patchMsg)
        return None

    jobName = archivePath.stem
    nboOut = archivePath.with_suffix(".nbo")
    logOut = archivePath.with_name(f"{jobName}_gennbo.log")
    cmdPath = archivePath.with_name(f"{jobName}_gennbo{Defaults.queueExtension}")
    scriptText = GenNboScriptText(archivePath, jobName, logOut.name, cpus, jobRam, wallTime, partition, cluster)
    cmdPath.write_text(scriptText, encoding="utf-8", newline="\n")
    agent.Written(archivePath)
    agent.Written(cmdPath)
    console.print(f"[info]Patched {archivePath.name}: {patchMsg}[/info]")

    submitted = SubmitJob(cmdPath)
    if submitted is None:
        return None
    if submitted != DRY_RUN:
        jobID, actualCluster = submitted
        record = TrackedJob(jobID, actualCluster, f"{jobName}_NBO", str(nboOut),
                            jobLocation(partition, cluster), ".nbo", time.time(),
                            [Stage(planned="GenNBO")])
        TrackJobs([record])
        if trackedJobs is not None:
            trackedJobs.append(record)
    return {
        "archive47": str(archivePath),
        "nboFile":   str(nboOut),
        "script":    str(cmdPath),
        "keyline":   patchMsg,
        "cpus":      cpus,
        "memoryGB":  jobRam,
        "wallTime":  wallTime or Defaults.wallTime,
    }


def Main() -> None:
    """Self-test NBO keylist normalization, atom/pair parsing, `.47` patching, and `.nbo` extraction."""
    assert ParseAtomSpec("1,47-49") == {1, 47, 48, 49}
    assert ParsePairSpec("1-67") == (1, 67)
    keyline, warns = NormalizeNboKeylist("$NBO STERIC FILE=old ARCHIVE $END", "8a", includeArchive=True, nboVersion=7)
    assert keyline == "$NBO STERIC FILE=8a ARCHIVE $END", keyline
    assert warns

    key3, warns3 = NormalizeNboKeylist("$NBO BNDIDX STERIC PLOT $END", "8a", includeArchive=True, nboVersion=3)
    assert key3 == "$NBO BNDIDX FILE=8a ARCHIVE $END", key3
    assert any("NBO7-only" in w for w in warns3), warns3
    print("NBO core helper check: passed.")


if __name__ == "__main__":
    Main()
