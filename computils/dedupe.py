"""Login-node-safe conformer deduplication using RDKit symmetry-aware RMSD and SciPy proper rotations (det = +1).

Never performs improper reflections so enantiomers are never collapsed. Designed for zero Textual imports and
identical behavior on Windows, macOS, and Linux login/compute nodes.
"""
from pathlib import Path
import math
import os
import sys
import warnings

# Ensure conda Library/bin DLLs resolve even when invoked via full python.exe path without `conda activate`
if sys.platform == "win32":
    _condaBin = Path(sys.prefix) / "Library" / "bin"
    if _condaBin.is_dir():
        _binStr = str(_condaBin)
        if _binStr not in os.environ.get("PATH", ""):
            os.environ["PATH"] = _binStr + os.pathsep + os.environ.get("PATH", "")
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(_binStr)

import numpy as np
from scipy.spatial.transform import Rotation

from .defaults import Defaults
from .eif      import HARTREE_TO_KCAL
from .fileops  import ExtractCoords, ExtractProgram, HasContent, MapFile


def ExtractLastCoordsFromOut(path: Path) -> tuple[list[str], list[tuple[float, float, float]]]:
    """Extract final atomic symbols and Cartesian coordinates (Angstrom) from an output/input/XYZ file."""
    p = Path(path)
    if not HasContent(p):
        return [], []
    with MapFile(p) as data:
        prog = ExtractProgram(data, p.suffix)
        if prog:
            fromInput = p.suffix in (Defaults.gaussianExtension, Defaults.orcaExtension)
            syms, xs, ys, zs = ExtractCoords(data, prog, fromInput=fromInput)
            if syms and len(syms) == len(xs) == len(ys) == len(zs):
                return list(syms), [(float(x), float(y), float(z)) for x, y, z in zip(xs, ys, zs)]
    try:
        import cclib
        from .elements import ATOMIC_SYMBOLS
        data = cclib.io.ccread(str(p))
        if data is not None and getattr(data, "atomcoords", None) is not None and len(data.atomcoords) > 0:
            nums = list(getattr(data, "atomnos", []))
            syms = [ATOMIC_SYMBOLS.get(int(n), f"X{n}") for n in nums]
            xyz = [(float(r[0]), float(r[1]), float(r[2])) for r in data.atomcoords[-1]]
            if len(syms) == len(xyz):
                return syms, xyz
    except Exception:
        pass
    return [], []


def _HeavySubset(symbols: list[str], coords: list[tuple[float, float, float]]) -> tuple[list[str], np.ndarray]:
    """Keep heavy atoms (excluding H/D/T); fall back to all atoms if molecule contains only hydrogens."""
    heavyIdx = [i for i, sym in enumerate(symbols) if sym.strip().capitalize() not in ("H", "D", "T")]
    if not heavyIdx:
        heavyIdx = list(range(len(symbols)))
    heavySyms = [symbols[i].strip().capitalize() for i in heavyIdx]
    arr = np.asarray([coords[i] for i in heavyIdx], dtype=float)
    return heavySyms, arr


def _ScipyProperRmsd(arrA: np.ndarray, arrB: np.ndarray) -> float:
    """Compute minimum heavy-atom RMSD over proper SO(3) rotations (det = +1) via SciPy Rotation.align_vectors."""
    n = len(arrA)
    if n == 0 or len(arrB) != n:
        return float("inf")
    if n <= 2:
        distA = float(np.linalg.norm(arrA[0] - arrA[-1])) if n == 2 else 0.0
        distB = float(np.linalg.norm(arrB[0] - arrB[-1])) if n == 2 else 0.0
        return abs(distA - distB) / math.sqrt(n)
    cA = arrA - arrA.mean(axis=0)
    cB = arrB - arrB.mean(axis=0)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Optimal rotation is not uniquely", category=UserWarning)
        rot, _ = Rotation.align_vectors(cA, cB)
    alignedB = rot.apply(cB)
    diff = cA - alignedB
    return float(np.sqrt(np.mean(np.sum(diff * diff, axis=1))))


_ORGANIC_HEAVY = frozenset({"C", "N", "O", "S", "P", "F", "Cl", "Br", "I", "B", "Si", "Se"})
_COV_RADII = {
    "B": 0.84, "C": 0.76, "N": 0.71, "O": 0.66, "F": 0.57,
    "Si": 1.11, "P": 1.07, "S": 1.05, "Cl": 1.02, "Se": 1.20, "Br": 1.20, "I": 1.39,
}


def _RdkitSymmetryRmsd(heavySyms: list[str], arrA: np.ndarray, arrB: np.ndarray) -> float | None:
    """Symmetry-aware heavy-atom RMSD (proper rigid transforms only) using organic bond graph; None on fallback."""
    if len(heavySyms) < 3 or len(arrA) != len(arrB) or not all(s in _ORGANIC_HEAVY for s in heavySyms):
        return None
    try:
        from rdkit import Chem, Geometry
        from rdkit.Chem import rdMolAlign

        def _buildMol(arr: np.ndarray):
            rw = Chem.RWMol()
            for sym in heavySyms:
                rw.AddAtom(Chem.Atom(sym))
            n = len(heavySyms)
            for i in range(n):
                ri = _COV_RADII[heavySyms[i]]
                for j in range(i + 1, n):
                    if float(np.linalg.norm(arr[i] - arr[j])) <= 1.28 * (ri + _COV_RADII[heavySyms[j]]):
                        rw.AddBond(i, j, Chem.BondType.SINGLE)
            mol = rw.GetMol()
            conf = Chem.Conformer(n)
            for idx, (x, y, z) in enumerate(arr):
                conf.SetAtomPosition(idx, Geometry.Point3D(float(x), float(y), float(z)))
            mol.AddConformer(conf, assignId=True)
            return mol

        molA = _buildMol(arrA)
        molB = _buildMol(arrB)
        if molA.GetNumBonds() == 0 or molA.GetNumBonds() != molB.GetNumBonds():
            return None
        # rdMolAlign.GetBestRMS uses proper Kabsch alignments only (no reflections) across topological automorphisms
        return float(rdMolAlign.GetBestRMS(molA, molB))
    except Exception:
        return None


def HeavyAtomRmsd(symbols: list[str], coordsA: list[tuple[float, float, float]],
                  coordsB: list[tuple[float, float, float]]) -> tuple[float, str]:
    """Return `(rmsd_angstrom, backend)` using symmetry-aware RDKit RMSD with automatic SciPy SO(3) fallback."""
    if not symbols or len(coordsA) != len(symbols) or len(coordsB) != len(symbols):
        return float("inf"), "mismatch"
    heavySyms, arrA = _HeavySubset(symbols, coordsA)
    _, arrB = _HeavySubset(symbols, coordsB)
    rdRmsd = _RdkitSymmetryRmsd(heavySyms, arrA, arrB)
    if rdRmsd is not None and math.isfinite(rdRmsd):
        return rdRmsd, "rdkit"
    return _ScipyProperRmsd(arrA, arrB), "scipy"


def DeduplicateConformers(candidates: list[dict], energyCutoffKcal: float | None = None,
                          rmsdCutoffA: float | None = None) -> tuple[list[dict], list[dict]]:
    """Partition converged conformers into `(unique, duplicates)` by `|dE|` (kcal/mol) and heavy-atom RMSD (A).

    Each candidate dict requires `name`, `energyHartree`, `symbols`, and `coords`. Lowest SCF energy is kept first.
    """
    eCut = float(Defaults.curseDedupeEnergy if energyCutoffKcal is None else energyCutoffKcal)
    rCut = float(Defaults.curseDedupeRmsd if rmsdCutoffA is None else rmsdCutoffA)
    ordered = sorted(candidates, key=lambda item: float(item["energyHartree"]))

    unique: list[dict] = []
    duplicates: list[dict] = []
    for cand in ordered:
        matchedRef: dict | None = None
        matchedDe = 0.0
        matchedRmsd = 0.0
        matchedBackend = ""
        for ref in unique:
            deKcal = abs(float(cand["energyHartree"]) - float(ref["energyHartree"])) * HARTREE_TO_KCAL
            if deKcal > eCut:
                continue
            if cand["symbols"] != ref["symbols"]:
                continue
            rmsd, backend = HeavyAtomRmsd(cand["symbols"], cand["coords"], ref["coords"])
            if rmsd < rCut:
                matchedRef = ref
                matchedDe = deKcal
                matchedRmsd = rmsd
                matchedBackend = backend
                break
        if matchedRef is not None:
            dup = dict(cand)
            dup["duplicateOf"] = matchedRef["name"]
            dup["deltaEKcal"] = round(matchedDe, 4)
            dup["rmsd"] = round(matchedRmsd, 4)
            dup["backend"] = matchedBackend
            duplicates.append(dup)
        else:
            unique.append(dict(cand))
    return unique, duplicates


def Main() -> None:
    """Self-test conformer deduplication: identical rotated structures dedupe; enantiomers & high-E stay separate."""
    syms = ["C", "F", "Cl", "Br", "H"]
    base = [
        (0.0, 0.0, 0.0),
        (1.35, 0.0, 0.0),
        (-0.58, 1.65, 0.0),
        (-0.64, -0.90, 1.56),
        (-0.36, -0.52, -0.89),
    ]
    rot = Rotation.from_euler("xyz", [42.0, -73.0, 115.0], degrees=True)
    rotated = [tuple((rot.apply(np.array(p)) + np.array([2.5, -1.0, 0.4])).tolist()) for p in base]
    mirror = [(x, y, -z) for (x, y, z) in base]

    cands = [
        {"name": "conf1", "energyHartree": -100.000020, "symbols": syms, "coords": base},
        {"name": "conf2_rot", "energyHartree": -100.000000, "symbols": syms, "coords": rotated},
        {"name": "conf3_enantiomer", "energyHartree": -100.000010, "symbols": syms, "coords": mirror},
        {"name": "conf4_highE", "energyHartree": -99.998000, "symbols": syms, "coords": base},
    ]
    uniq, dups = DeduplicateConformers(cands, energyCutoffKcal=0.05, rmsdCutoffA=0.15)
    assert [u["name"] for u in uniq] == ["conf1", "conf3_enantiomer", "conf4_highE"], uniq
    assert [d["name"] for d in dups] == ["conf2_rot"] and dups[0]["duplicateOf"] == "conf1", dups

    # Verify SciPy fallback on metal/noble-gas complex (bypasses organic bond graph safely)
    rmsdVal, backend = HeavyAtomRmsd(["Pt", "Cl", "Ar", "F"], [(0, 0, 0), (4.0, 0, 0), (0, 4.0, 0), (0, 0, 4.0)],
                                     [(0, 1, 0), (0, 5.0, 0), (-4.0, 1, 0), (0, 1, 4.0)])
    assert backend == "scipy" and rmsdVal < 1e-6, (rmsdVal, backend)
    # Also verify collinear case emits no warning under -W error
    rmsdLin, backendLin = HeavyAtomRmsd(["Pt", "Cl", "Ar"], [(0, 0, 0), (5.0, 0, 0), (-5.0, 0, 0)],
                                        [(0, 1, 0), (0, 6.0, 0), (0, -4.0, 0)])
    assert backendLin == "scipy" and rmsdLin < 1e-6, (rmsdLin, backendLin)
    print("Conformer deduplication check: passed.")


if __name__ == "__main__":
    Main()
