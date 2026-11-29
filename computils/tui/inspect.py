"""Read-only file inspection for the TUI. No Textual imports, so everything here can be tested headless.

Everything reuses the CLI's extractors, and nothing here writes files, prompts, or mutates the Catalog:
project files are always resolved with required=False (the required path can prompt, which would hang the TUI).
"""
from dataclasses import dataclass, field
from pathlib import Path

from rich.text import Text

from ..actions  import Action
from ..console  import console
from ..catalog  import Catalog, RouteTemplate
from ..defaults import Defaults
from ..fileops  import (MapFile, HasContent, ExtractFrom, ExtractTermination, IdentifyMethod,
                        OrcaBlockName, ExtractProgram, PROGRAMS, TERMINATION_TAIL)
from ..jobs     import RenderStages, StagesProblem
from ..molecule import Molecule
from ..info     import FileFacts, OutputExtensions, SourceProgramName, Status

def Styled(text: str, styleName: str) -> Text:
    """Text in one of the CLI's semantic styles (error, good, ...). ApplyTheme has already chosen lowColor or hexCode."""
    return Text(text, style=console.get_style(styleName) if styleName else "")


def ActionExtensions(action: Action) -> tuple[str, ...]:
    """File types each action can take. Defaults is read at call time, since extensions come from the TOML config."""
    match action:
        case Action.RUN:        return Defaults.gaussianExtension, Defaults.orcaExtension
        case Action.CUBE:       return ".chk", ".fchk"
        case Action.FORM_CHECK: return (".chk",)
        # Outputs (the last geometry) and inputs (their own)
        case Action.XYZ:        return Defaults.gaussianExtension, Defaults.orcaExtension, *OutputExtensions()
        # GoodVibes reads program outputs, and .out is the only one this group ever feeds it
        case Action.GOODVIBES:  return (Defaults.outputExtension,)
        case _:                 return OutputExtensions()



def _Termination(path: Path) -> str:
    """The termination variant found in an output file, or '' if none (still running, killed, or empty)."""
    return ExtractFrom(path, ExtractTermination, -TERMINATION_TAIL, empty="")


def FileStatus(path: Path) -> str:
    """Normal / Error / Unknown for output files, and '—' for anything else."""
    if path.suffix not in OutputExtensions():
        return "—"
    return Status(_Termination(path))


def JobSummary(path: Path) -> tuple[str, str]:
    """(program name, Normal / Error / Unknown, or Input) for a prior job's row (the input builders), from one map."""
    if not HasContent(path):
        return "", "Empty"
    with MapFile(path) as data:
        program = ExtractProgram(data, path.suffix)
        status = "Input" if path.suffix == program else Status(ExtractTermination(data, -TERMINATION_TAIL))
    return SourceProgramName(program), status


def ProgramName(method: str, programOf: dict | None = None) -> str:
    # Same lookup as extensionGetter, without its console warning
    program = PROGRAMS.get((Catalog.programOf if programOf is None else programOf).get(method))
    return program[0] if program else ""


def FileDetails(path: Path) -> dict[str, str]:
    """The Details pane fields for one file: info.FileFacts (the same reading as `cu -info`), formatted. Missing
    values are '—'. An input shows only what it says itself: its Stages (what each one runs) in place of an output's
    Status."""
    details = {"Status": "—", "Stages": "—", "Charge": "—", "Mult": "—", "Spin": "—", "Method": "—", "Program": "—",
               "CPU": "—", "Mem": "—", "Keys": "—"}
    facts = FileFacts(path, full=False)
    if facts["kind"] == "empty":
        return details
    if facts["kind"] == "eif":
        count = facts.get("entries", 0)
        suffix = "Entry" if count == 1 else "Entries"
        problems = facts.get("problems", [])
        details["Status"] = (f"{count} {suffix} ({len(problems)} Problem{'s' if len(problems) != 1 else ''})"
                             if problems else f"{count} {suffix}")
        details["Program"] = "Extended Input"
        return details
    if facts["kind"] == "output":
        details["Status"] = facts.get("termination", "").title() or "Unknown (No Termination Line)"
    if "stages" in facts:
        details["Stages"] = f"{len(facts['stages'])} ({' → '.join(facts['stages'])})"
    if "multiplicity" in facts:
        details["Charge"], details["Mult"] = str(facts.get("charge", "—")), str(facts["multiplicity"])
        # A CREST output has no spin classification (xTB has no broken-symmetry singlets)
        if "spin" in facts:
            details["Spin"] = f"{facts['spin']} ({facts['spinReason']})"
        # Charge and multiplicity the atoms can't have: no spin to speak of
        if "electronProblem" in facts:
            details["Spin"] = facts["electronProblem"]
    method, basis = facts.get("method", ""), facts.get("basis", "")
    if method:
        details["Method"] = f"{method}/{basis}" if basis else method
    # The program that wrote the file; for a file of neither program's, the one its method runs in
    details["Program"] = facts.get("program") or (ProgramName(method) if method else "") or "—"
    # A CREST output's options (its level, solvation and thresholds) stand where a route's keywords do
    details["Keys"] = facts.get("keys") or facts.get("options") or "—"
    if "cpus" in facts:
        details["CPU"] = str(facts["cpus"])
        details["Mem"] = f"{facts['memoryGB']} GB" if "memoryGB" in facts else "—"
    return details


# ─── Builder route preview ───────────────────────────────────────────────

@dataclass
class PreviewRow:
    spin: str = ""
    spans: list[tuple[str, str]] = field(default_factory=list)   # (text, origin): origin is method / base / added
    tags: list[str] = field(default_factory=list)
    carried: list[str] = field(default_factory=list)                # names of the template's own %blocks (re-run)
    problem: str = ""                                               # non-empty -> this job would be skipped


def RouteSpans(route: str, base: str) -> list[tuple[str, str]]:
    """Mark each part of a rendered route as the method, part of the written base route, or added by CompUtils."""
    baseTokens = {token.upper() for token in base.split()}
    method = IdentifyMethod(route)
    spans, methodSeen = [], False
    for position, token in enumerate(route.split()):
        if position:
            spans.append((" ", "base"))
        origin = "base" if token.upper() in baseTokens else "added"
        methodPart = token.split("/")[0]
        if method and not methodSeen and IdentifyMethod(methodPart) == method:
            methodSeen = True
            # A U/RO reference prefix CompUtils added sits in front of the method name
            prefixLength = len(methodPart) - len(method) if methodPart.upper().endswith(method.upper()) else 0
            if prefixLength:
                spans.append((methodPart[:prefixLength], origin))
            spans.append((methodPart[prefixLength:], "method"))
            if token[len(methodPart):]:
                spans.append((token[len(methodPart):], "base"))
            continue
        spans.append((token, origin))
    return spans


# How each part of a rendered route is coloured
SPAN_STYLES = {"method": "operation", "added": "good", "base": ""}


def RenderedRow(row: PreviewRow, template: RouteTemplate, molecule: Molecule, elements: set[str],
                texts: dict | None = None, stage: int | None = None, programOf: dict | None = None) -> PreviewRow:
    """Fill row with the template rendered for molecule (spans, orcablocks tags) and why genFile would skip the job.
    A method with stages shows them all, joined by ' → ', or only stage N (the config editor's strip, which follows the
    cursor); keywords the chaining adds show as added. texts: unsaved keylists.cusf text to check against instead
    of the files, and programOf the unsaved method map (the config editor)."""
    rendered = RenderStages(template, molecule)
    shown = range(len(rendered)) if stage is None else [stage - 1]
    row.spans, row.tags = [], []
    for index in shown:
        if row.spans:
            row.spans.append(("  →  ", "base"))
        row.spans += RouteSpans(rendered[index].route, template.stages[index].base)
        row.tags += [tag for tag in rendered[index].tags if tag not in row.tags]
    row.carried = [OrcaBlockName(block) for block in template.blocks]
    row.problem = StagesProblem(template, molecule, elements, texts, programOf)
    return row


def RowText(row: PreviewRow) -> Text:
    """A rendered route, coloured by origin, then its orcablocks tags and any skip reason."""
    line = Text()
    for text, origin in row.spans:
        line.append_text(Styled(text, SPAN_STYLES[origin]))
    if row.tags:
        line.append_text(Styled(f"  ← orcablocks {' '.join('{' + tag + '}' for tag in row.tags)}", "good"))
    if row.carried:
        line.append_text(Styled(f"  ← carried {' '.join('%' + name for name in row.carried)}", "good"))
    if row.problem:
        line.append_text(Styled(f"  ⚠ {row.problem}", "warning"))
    return line


