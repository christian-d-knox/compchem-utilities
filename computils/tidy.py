"""Promote converged `_re#` outputs to canonical stems and archive failed attempts (`cu -tidy`)."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import regex

from . import agent
from .console import console
from .datafile import Attempt, DataPath, Lookup, PromoteDataFile, Record, RootName
from .defaults import Defaults
from .fileops import fileCreation, HasContent
from .info import FileFacts, OutputExtensions
from .stalk import ENDED, LoadTracked, NTS_LOG


_FAIL_STEM_RE = regex.compile(r"_fail\d+$", regex.IGNORECASE)
_COMPANION_SUFFIXES = (
    ".gjf", ".com", ".inp", ".out", ".log", ".cmd",
    ".chk", ".fchk", ".rwf", ".47", ".nbo",
    ".chain.json", NTS_LOG, ".nts.log",
    *(f".{n}" for n in range(31, 42)),
)


def _TrailingRe(stem: str) -> tuple[str, int]:
    pat = regex.compile(rf"^(.+){regex.escape(Defaults.reRunExtra)}(\d*)$")
    matched = pat.fullmatch(stem)
    if not matched:
        return stem, 0
    return matched.group(1), int(matched.group(2) or 1)


def SplitAttemptStem(stem: str) -> tuple[str, int, str, int]:
    """Return `(canonicalStem, optAttempt, tag, tailAttempt)` for a CompUtils job stem."""
    beforeTail, tailAttempt = _TrailingRe(stem)
    spEsc = regex.escape(Defaults.singlePointExtra)
    crestEsc = regex.escape(Defaults.crestExtra)
    for pattern in (
        regex.compile(rf"^(.+?)(-\d+-[^-]+{spEsc})$"),
        regex.compile(rf"^(.+?)({spEsc})$"),
        regex.compile(rf"^(.+?)({crestEsc})$"),
    ):
        matched = pattern.fullmatch(beforeTail)
        if matched:
            optPrefix, tag = matched.group(1), matched.group(2)
            optRoot, optAttempt = _TrailingRe(optPrefix)
            return f"{optRoot}{tag}", optAttempt, tag, tailAttempt
    return beforeTail, tailAttempt, "", 0


def CanonicalStem(stem: str) -> str:
    """Return canonical stem for `stem` (`baseName_re2_SP_re3` -> `baseName_SP`, `baseName_re2` -> `baseName`)."""
    return SplitAttemptStem(stem)[0]


def HasReRunSuffix(stem: str) -> bool:
    """True when `stem` carries any `_re` suffix (`_re`, `_re2`, or opt `_re` before `_SP`)."""
    canonical, optAttempt, _, tailAttempt = SplitAttemptStem(stem)
    return canonical != stem or optAttempt > 0 or tailAttempt > 0


def _IsFailArchive(stem: str) -> bool:
    return _FAIL_STEM_RE.search(stem) is not None


def _AttemptOrderKey(stem: str, path: Path) -> tuple[int, int, float, str]:
    _, optAttempt, _, tailAttempt = SplitAttemptStem(stem)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return optAttempt, tailAttempt, mtime, stem


def _OutputPriority(path: Path) -> int:
    # Prefer primary Defaults.outputExtension (.out) over .log if both exist for one stem
    return 0 if path.suffix == Defaults.outputExtension else 1


def _CollectOutputsByStem(folder: Path) -> dict[str, Path]:
    exts = OutputExtensions()
    byStem: dict[str, Path] = {}
    for entry in sorted(folder.iterdir()):
        if not entry.is_file() or entry.suffix not in exts:
            continue
        if _IsFailArchive(entry.stem):
            continue
        prev = byStem.get(entry.stem)
        if prev is None or _OutputPriority(entry) < _OutputPriority(prev):
            byStem[entry.stem] = entry
    return byStem


def _HasCompanionJobFiles(folder: Path, stem: str) -> bool:
    for suffix in (Defaults.gaussianExtension, ".com", Defaults.orcaExtension, Defaults.queueExtension, ".chk"):
        if (folder / f"{stem}{suffix}").exists():
            return True
    return False


def _CompanionItems(folder: Path, stem: str) -> tuple[list[Path], list[Path]]:
    """Return `(files, dirs)` belonging strictly to job attempt `stem` (never `.xyz`, `.cudf`, `.cueif`, `.curse.json`)."""
    suffixes = {
        *_COMPANION_SUFFIXES,
        Defaults.gaussianExtension,
        Defaults.orcaExtension,
        Defaults.outputExtension,
        Defaults.queueExtension,
    }
    files: list[Path] = []
    for suffix in sorted(suffixes):
        candidate = folder / f"{stem}{suffix}"
        if candidate.is_file():
            files.append(candidate)
    dirs: list[Path] = []
    scratchDir = folder / f"{stem}{Defaults.scratchFolderExtra}"
    if scratchDir.is_dir():
        dirs.append(scratchDir)
    return files, dirs


def _ActiveRootsInFolder(folder: Path) -> set[str]:
    """Roots that still have live SLURM jobs, unresolved NTS steps, or active `.curse.json` barriers."""
    active: set[str] = set()
    resolvedFolder = folder.resolve()
    try:
        tracked = LoadTracked()
    except Exception:
        tracked = []
    for job in tracked:
        outPath = Path(job.outputPath)
        try:
            sameDir = outPath.parent.resolve() == resolvedFolder
        except OSError:
            sameDir = False
        if not sameDir:
            continue
        liveJob = not getattr(job, "ended", job.state == ENDED)
        pendingNts = bool(job.nevaTouch) and not job.cancelled and not job.stepOutcome
        if liveJob or pendingNts:
            active.add(RootName(outPath.stem))
            active.add(RootName(job.name))

    from .curse import BRANCH_TERMINAL, CURSE_SUFFIX, ReadManifest
    for manifestPath in folder.glob(f"*{CURSE_SUFFIX}"):
        manifest = ReadManifest(manifestPath)
        if not manifest:
            continue
        if manifest.get("barrierClaimed"):
            continue
        branches = (manifest.get("branches") or {}).values()
        if any(b.get("state") not in BRANCH_TERMINAL for b in branches):
            base = manifest.get("baseName")
            if base:
                active.add(base)
                active.add(RootName(base))
    return active


def _MaxExistingFailIndex(failDir: Path, canonical: str) -> int:
    if not failDir.is_dir():
        return 0
    pattern = regex.compile(rf"^{regex.escape(canonical)}_fail(\d+)(?:\.|{regex.escape(Defaults.scratchFolderExtra)}$|$)",
                            regex.IGNORECASE)
    highest = 0
    for entry in failDir.iterdir():
        matched = pattern.match(entry.name)
        if matched:
            highest = max(highest, int(matched.group(1)))
    return highest


def FindUnpromotedGroups(folder: Path, targetRoots: set[str] | None = None) -> dict[str, list[Path]]:
    """Return `{canonicalStem: [outputPaths...]}` for groups containing un-promoted `_re` outputs."""
    byStem = _CollectOutputsByStem(folder)
    grouped: dict[str, list[tuple[str, Path]]] = {}
    for stem, path in byStem.items():
        if targetRoots is not None and RootName(stem) not in targetRoots:
            continue
        canonical = CanonicalStem(stem)
        grouped.setdefault(canonical, []).append((stem, path))
    unpromoted: dict[str, list[Path]] = {}
    for canonical, entries in grouped.items():
        if any(HasReRunSuffix(stem) for stem, _ in entries):
            unpromoted[canonical] = [path for _, path in sorted(entries, key=lambda item: _AttemptOrderKey(item[0], item[1]))]
    return unpromoted


@dataclass
class _MoveOp:
    src: Path
    dst: Path
    isDir: bool = False


@dataclass
class _GroupPlan:
    canonical: str
    root: str
    winnerStem: str
    winnerOut: Path
    promotedOutName: str
    losers: list[str]
    failCountAdd: int
    archiveOps: list[_MoveOp] = field(default_factory=list)
    promoteOps: list[_MoveOp] = field(default_factory=list)
    failLabels: list[str] = field(default_factory=list)


def _ReadStatus(outPath: Path) -> tuple[bool, dict]:
    facts = Lookup(outPath)
    if facts is None:
        facts = FileFacts(outPath)
    ok = facts.get("status") == "Normal" and not facts.get("outOfSteps")
    return ok, facts


def _PlanFolder(folder: Path, failDirName: str, targetRoots: set[str] | None = None) -> tuple[list[_GroupPlan], list[str]]:
    byStem = _CollectOutputsByStem(folder)
    grouped: dict[str, list[tuple[str, Path]]] = {}
    for stem, path in byStem.items():
        if targetRoots is not None and RootName(stem) not in targetRoots:
            continue
        grouped.setdefault(CanonicalStem(stem), []).append((stem, path))

    activeRoots = _ActiveRootsInFolder(folder)
    failDir = folder / failDirName
    plans: list[_GroupPlan] = []
    skippedRoots: set[str] = set()

    for canonical in sorted(grouped):
        entries = grouped[canonical]
        root = RootName(canonical)
        if not any(HasReRunSuffix(stem) for stem, _ in entries) and len(entries) <= 1:
            continue
        if root in activeRoots:
            if root not in skippedRoots:
                agent.Skip(root, "active tracked job or open CURSE chain; wait until jobs finish before -tidy")
                skippedRoots.add(root)
            continue

        scored: list[tuple[tuple[bool, int, int, int, float], str, Path]] = []
        for stem, outPath in entries:
            ok, _ = _ReadStatus(outPath)
            optAttempt, tailAttempt, mtime, _ = _AttemptOrderKey(stem, outPath)
            # Highest rank wins: succeeded > later opt > later re-run > newer mtime
            rankKey = (ok, optAttempt, tailAttempt, Attempt(stem), mtime)
            scored.append((rankKey, stem, outPath))
        scored.sort(key=lambda item: item[0], reverse=True)
        bestRank, winnerStem, winnerOut = scored[0]
        if not bestRank[0]:
            agent.Skip(canonical, "no converged attempt succeeded; resolve/re-run before -tidy")
            continue

        losers = [stem for _, stem, _ in sorted(scored[1:], key=lambda item: _AttemptOrderKey(item[1], item[2]))]
        # If canonical has orphaned companion job files (e.g. .gjf/.cmd without .out) and winner != canonical,
        # archive the orphaned stem too so promotion doesn't collide
        if winnerStem != canonical and canonical not in {s for s, _ in entries} and _HasCompanionJobFiles(folder, canonical):
            losers.insert(0, canonical)

        if not losers and winnerStem == canonical:
            continue

        nextIdx = _MaxExistingFailIndex(failDir, canonical) + 1
        archiveOps: list[_MoveOp] = []
        failLabels: list[str] = []
        for offset, loserStem in enumerate(losers):
            failStem = f"{canonical}_fail{nextIdx + offset}"
            failLabels.append(failStem)
            files, dirs = _CompanionItems(folder, loserStem)
            for src in files:
                suffix = src.name[len(loserStem):]
                archiveOps.append(_MoveOp(src, failDir / f"{failStem}{suffix}", isDir=False))
            for srcDir in dirs:
                suffix = srcDir.name[len(loserStem):]
                archiveOps.append(_MoveOp(srcDir, failDir / f"{failStem}{suffix}", isDir=True))

        promoteOps: list[_MoveOp] = []
        promotedOutName = f"{canonical}{winnerOut.suffix}"
        if winnerStem != canonical:
            files, dirs = _CompanionItems(folder, winnerStem)
            for src in files:
                suffix = src.name[len(winnerStem):]
                promoteOps.append(_MoveOp(src, folder / f"{canonical}{suffix}", isDir=False))
            for srcDir in dirs:
                suffix = srcDir.name[len(winnerStem):]
                promoteOps.append(_MoveOp(srcDir, folder / f"{canonical}{suffix}", isDir=True))

        # Verify zero destination conflicts (accounting for files/dirs vacated by archiveOps)
        vacated = {op.src.resolve() for op in archiveOps}
        conflict = next(
            (op.dst for op in [*archiveOps, *promoteOps]
             if op.dst.exists() and op.dst.resolve() not in vacated),
            None,
        )
        if conflict is not None:
            agent.Skip(canonical, f"target already exists: {conflict.name}")
            continue

        plans.append(_GroupPlan(
            canonical=canonical,
            root=root,
            winnerStem=winnerStem,
            winnerOut=winnerOut,
            promotedOutName=promotedOutName,
            losers=losers,
            failCountAdd=len(losers),
            archiveOps=archiveOps,
            promoteOps=promoteOps,
            failLabels=failLabels,
        ))
    return plans, sorted(skippedRoots)


def RunTidy(files: list[Path] | None = None, failDir: str = "") -> list[dict]:
    """Archive superseded `_re`/failed job attempts into `<failDir>/` and promote winners to canonical stems."""
    failFolder = (failDir or Defaults.tidyFailFolder or "fails").strip()
    if not failFolder or Path(failFolder).is_absolute() or ".." in Path(failFolder).parts:
        raise agent.UsageError(f"--fail-dir must be a folder name inside the working directory (got '{failFolder}').")

    byFolder: dict[Path, set[str] | None] = {}
    if not files:
        byFolder[Path.cwd().resolve()] = None
    else:
        for path in files:
            resolved = Path(path).resolve()
            if resolved.is_dir():
                byFolder.setdefault(resolved, None)
            elif resolved.exists() or resolved.parent.is_dir():
                root = RootName(resolved.stem)
                if resolved.parent not in byFolder:
                    byFolder[resolved.parent] = {root}
                elif byFolder[resolved.parent] is not None:
                    byFolder[resolved.parent].add(root)
            else:
                agent.Skip(str(path), "No such file or folder")

    summaries: list[dict] = []
    for folder, targetRoots in byFolder.items():
        plans, _ = _PlanFolder(folder, failFolder, targetRoots)
        if not plans:
            console.print(f"[info]Nothing to tidy in {folder}.[/info]")
            continue

        if agent.dryRun:
            for plan in plans:
                console.print(
                    f"[info]Dry run ({plan.canonical}): promote {plan.winnerOut.name} -> {plan.promotedOutName}; "
                    f"archive {', '.join(plan.losers) or 'none'} -> {failFolder}/ (+{plan.failCountAdd} failures).[/info]"
                )
                entry = {
                    "folder": str(folder),
                    "canonical": plan.canonical,
                    "root": plan.root,
                    "promotedFrom": plan.winnerOut.name,
                    "promotedTo": plan.promotedOutName,
                    "archived": [f"{failFolder}/{lbl}" for lbl in plan.failLabels],
                    "failuresAdded": plan.failCountAdd,
                    "dryRun": True,
                }
                summaries.append(entry)
                agent.Result(entry)
            continue

        # 1. Execute filesystem moves (archives first to clear canonical slots, then promotions)
        (folder / failFolder).mkdir(parents=True, exist_ok=True)
        for plan in plans:
            for op in plan.archiveOps:
                shutil.move(str(op.src), str(op.dst))
                agent.Written(op.dst)
            for op in plan.promoteOps:
                shutil.move(str(op.src), str(op.dst))
                agent.Written(op.dst)

        # 2. Update each root's `<root>.cudf` cleanly (Record if not yet recorded, then PromoteDataFile)
        byRoot: dict[str, list[_GroupPlan]] = {}
        for plan in plans:
            byRoot.setdefault(plan.root, []).append(plan)

        for root, rootPlans in byRoot.items():
            dataPath = folder / fileCreation(root, Defaults.dataExtension)
            renames: dict[str, str] = {}
            failureAdds: dict[str, int] = {}
            for plan in rootPlans:
                promotedOut = folder / plan.promotedOutName
                renames[plan.winnerOut.name] = plan.promotedOutName
                if plan.failCountAdd > 0:
                    failureAdds[plan.promotedOutName] = plan.failCountAdd
                # Ensure winner is recorded in `<root>.cudf` before setting/incrementing Failures
                if promotedOut.is_file():
                    facts = FileFacts(promotedOut)
                    Record(promotedOut, facts)
            if HasContent(dataPath):
                PromoteDataFile(dataPath, renames, failureAdds)
                agent.Written(dataPath)

        for plan in plans:
            console.print(
                f"[good]Tidied {plan.canonical}: {plan.winnerOut.name} -> {plan.promotedOutName}; "
                f"archived {len(plan.losers)} attempt(s) to {failFolder}/ (Failures +{plan.failCountAdd}).[/good]"
            )
            entry = {
                "folder": str(folder),
                "canonical": plan.canonical,
                "root": plan.root,
                "promotedFrom": plan.winnerOut.name,
                "promotedTo": plan.promotedOutName,
                "archived": [f"{failFolder}/{lbl}" for lbl in plan.failLabels],
                "failuresAdded": plan.failCountAdd,
            }
            summaries.append(entry)
            agent.Result(entry)

    if summaries or not agent.report.skipped:
        agent.Acted()
    return summaries
