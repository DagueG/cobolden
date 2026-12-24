"""Generated test suites: building, saving, loading, replaying."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import values as V
from .ast import Program, Ref, Str
from .cases import Case, FileInput
from .cics import Call
from .explorer import Explorer, _elementary, ordinal, plausible, program_statements
from .layout import GNU, IBM, NUM, Item, Type
from .mutants import Bench, Score, score, strengthen, unmask
from .parser import ParseError, parse_file
from .runner import KNOWN, Outcome, Runner, compare
from .source import SourceError

FORMAT = 1
SUFFIXES = (".cbl", ".CBL", ".cob", ".COB", ".cobol")
Say = Callable[[str], None]


# --------------------------------------------------------------------------
# Bytes in JSON
# --------------------------------------------------------------------------


def put(data: bytes | None) -> str | None:
    """Readable when it can be; ``hex:`` otherwise."""
    if data is None:
        return None
    if all(32 <= c < 127 for c in data) and not data.startswith(b"hex:"):
        return data.decode("ascii")
    return "hex:" + bytes(data).hex()


def get(text: str | None) -> bytes | None:
    if text is None:
        return None
    return bytes.fromhex(text[4:]) if text.startswith("hex:") else text.encode("ascii")


def case_to_json(c: Case) -> dict[str, Any]:
    out: dict[str, Any] = {"name": c.name, "reason": c.reason}
    out["files"] = {
        name: {"organization": f.organization, "present": f.present, "size": [f.low, f.high], "keys": [list(k) for k in f.keys],
               "duplicates": list(f.duplicates), "records": [put(r) for r in f.records]}
        for name, f in sorted(c.files.items())}
    for name in ("stdin", "args"):
        if getattr(c, name):
            out[name] = [put(x) for x in getattr(c, name)]
    if c.faults:
        out["faults"] = [[*k, v] for k, v in sorted(c.faults.items())]
    if c.replies:
        out["replies"] = [[*k, put(v)] for k, v in sorted(c.replies.items())]
    if c.clock:
        out["clock"] = c.clock
    return out


def case_from_json(d: dict[str, Any]) -> Case:
    c = Case(name=d["name"], reason=d["reason"])
    for name, f in d["files"].items():
        entry = FileInput(f["organization"], [get(r) for r in f["records"]], tuple(tuple(k) for k in f["keys"]),  # type: ignore[misc]
                          tuple(f["duplicates"]), *f["size"], f["present"])
        entry.numbers = list(range(1, len(entry.records) + 1)) if f["organization"] == "RELATIVE" else []
        c.files[name] = entry
    c.stdin = [get(x) for x in d.get("stdin", [])]  # type: ignore[misc]
    c.args = [get(x) for x in d.get("args", [])]  # type: ignore[misc]
    c.faults = {(a, b, n): v for a, b, n, v in d.get("faults", [])}
    c.replies = {(a, n, k): get(v) for a, n, k, v in d.get("replies", [])}  # type: ignore[misc]
    c.clock = d.get("clock", {})
    return c


def outcome_to_json(o: Outcome) -> dict[str, Any]:
    out: dict[str, Any] = {"ending": o.ending, "code": o.code, "stdout": [put(x) for x in o.stdout]}
    if o.files:
        out["files"] = {k: None if v is None else [put(r) for r in v] for k, v in sorted(o.files.items())}
    if any(o.args):
        out["args"] = [put(x) for x in o.args]
    if o.seen:
        out["seen"] = [put(x) for x in o.seen]
    return out


def outcome_from_json(d: dict[str, Any]) -> Outcome:
    return Outcome(d["ending"], d["code"], [get(x) for x in d["stdout"]],  # type: ignore[misc]
                   {k: None if v is None else [get(r) for r in v] for k, v in d.get("files", {}).items()},
                   [get(x) for x in d.get("args", [])], seen=[get(x) for x in d.get("seen", [])])  # type: ignore[misc]


def calls_to_json(calls: list[Call]) -> list[Any]:
    return [[c.command, c.code, c.names, [len(x) for x in c.before], [put(x) for x in c.after]] for c in calls]


def calls_from_json(rows: list[Any]) -> list[Call]:
    from .online import mark

    return [Call(mark(command), command, [bytes(n) for n in sizes], [get(x) for x in after], code, names)
            for command, code, names, sizes, after in rows]


# --------------------------------------------------------------------------
# A program and everything it needs
# --------------------------------------------------------------------------


@dataclass(slots=True)
class Project:
    source: Path
    copy_dirs: list[Path]
    library: list[Path]
    dialect: str = "ibm"
    fmt: str = "auto"
    programs: list[Program] = field(default_factory=list)
    sources: list[Path] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)  # called, but no source found

    def load(self) -> Project:
        """Parse the program and, transitively, the programs it calls."""
        self.programs, self.sources, self.unknown = [], [], []
        pending, seen = [self.source.resolve()], set()
        while pending:
            path = pending.pop(0)
            if path in seen:
                continue
            seen.add(path)
            found = parse_file(path, [*self.copy_dirs, path.parent], self.fmt)
            self.programs += found
            self.sources.append(path)
            known = {p.name for p in self._all(self.programs)}
            for name in sorted(called(found) - known - KNOWN):
                other = self._find(name)
                if other is not None:
                    pending.append(other)
                elif name not in self.unknown:
                    self.unknown.append(name)
        return self

    def _all(self, programs: list[Program]) -> list[Program]:
        return [q for p in programs for q in (p, *self._all(p.nested))]

    def _find(self, name: str) -> Path | None:
        for folder in (self.source.resolve().parent, *self.library):
            for stem in (name, name.lower()):
                for suffix in SUFFIXES:
                    if (folder / (stem + suffix)).is_file():
                        return (folder / (stem + suffix)).resolve()
        return None

    def explorer(self, **options: Any) -> Explorer:
        return Explorer(self.programs, IBM if self.dialect == "ibm" else GNU, **options)

    def runner(self, work: Path, shapes: dict[str, Any], stubs: set[str]) -> Runner:
        own = program_statements([p for p in self.programs if Path(p.file).resolve() == self.sources[0]])
        return Runner(self.sources, self.programs, work, [*self.copy_dirs, self.source.resolve().parent],
                      IBM if self.dialect == "ibm" else GNU, shapes, stubs | set(self.unknown), self.fmt, own)


def called(programs: list[Program]) -> set[str]:
    return {s.a["program"].value.strip().upper() for s in program_statements(programs)
            if s.verb == "CALL" and isinstance(s.a["program"], Str)}


# --------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------


def simplify(bench: Bench, ex: Explorer, case: Case, needed: set[tuple[int, Any]], deadline: float) -> Case:
    """Put back ordinary values wherever the case does not depend on them."""

    def holds(candidate: Case) -> bool:
        return needed <= bench.outline(candidate)

    best = case
    for path, f in case.files.items():
        shape = ex.shapes.get(path)
        if shape is None or not f.present:
            continue
        for n in range(len(f.records) - 1, -1, -1):  # fewer records first
            if time.time() > deadline:
                return best
            other = best.copy()
            if len(other.files[path].records) > n:
                del other.files[path].records[n]
                other.files[path].tidy()
                if holds(other):
                    best = other
        for n in range(len(best.files[path].records)):
            for offset, size, t, _ in shape.fields:
                if time.time() > deadline:
                    return best
                record = best.files[path].records[n]
                if any(offset < k + s and k < offset + size for k, s in shape.keys):
                    continue
                usual = plausible(t, size, 1, False)
                if record[offset : offset + size] == usual:
                    continue
                other = best.copy()
                other.files[path].records[n] = record[:offset] + usual + record[offset + size :]
                if holds(other):
                    best = other
    for key in list(best.replies):
        if time.time() > deadline:
            return best
        data = best.replies[key]
        for start, stop in _runs(data):
            for plain in (b"\0", b"A", b"1"):
                easy = data[:start] + plain * (stop - start) + data[stop:]
                if easy == data:
                    break
                other = best.copy()
                other.replies[key] = easy
                if holds(other):
                    best, data = other, easy
                    break
    for key in list(best.faults):
        other = best.copy()
        del other.faults[key]
        if holds(other):
            best = other
    best.name, best.reason = case.name, case.reason
    return best


def _runs(data: bytes) -> list[tuple[int, int]]:
    """Stretches of keyed characters in a screen."""
    out, start = [], -1
    for k, c in enumerate((*data, 0)):
        if c and start < 0:
            start = k
        elif not c and start >= 0:
            out.append((start, k))
            start = -1
    return out


def generate(project: Project, work: Path, seconds: float = 60, strong: bool = True, say: Say = lambda text: None) -> dict[str, Any]:
    ex = project.explorer(seconds=seconds, log=say)
    report = ex.explore()
    statements = list(ex.statements.values())
    bench = Bench(project.programs, ex.dialect, ex.hooks, ex.online)
    cases = [c for c, _ in report.kept]
    say(f"{len(cases)} cases cover {len(report.branches & report.all_branches)} of {len(report.all_branches)} branches")

    marks: dict[str, set[tuple[int, Any]]] = {}
    left = set(report.branches)
    for c in sorted(cases, key=lambda c: c.weight()):
        got = bench.outline(c)
        marks[c.name] = got & left  # the branches this case is there for
        left -= got
    deadline = time.time() + seconds / 3
    cases = [simplify(bench, ex, c, marks[c.name], deadline) for c in cases]

    result = Score()
    if strong:
        own = [s for s in statements if Path(s.file).resolve() == project.sources[0]]
        result = score(bench, own, cases, time.time() + seconds / 2)
        limits = ex.edges(seconds / 6)
        pool = limits + sorted(ex.pool, key=lambda c: c.weight())
        extra, result.survivors = strengthen(bench, result.survivors, pool, deadline=time.time() + seconds / 3)
        cases += extra
        extra, result.survivors = unmask(bench, result.survivors, limits + cases, ex.vary, time.time() + seconds / 3)
        cases += extra
        say(f"{len(extra)} more cases added to notice small mistakes")
    for n, c in enumerate(cases, 1):
        c.name = f"case-{n:03}"

    results = [ex.run(c) for c in cases]
    stubs = {name for r in results for name, *_ in r.calls} | set(project.unknown)
    runner = project.runner(work, ex.shapes, stubs)
    runner.build()
    seen: set[int] = set()
    ways: set[tuple[int, Any]] = set()
    shown: dict[Any, str] = {}  # finding -> test that exhibits it
    rows, disagreements = [], []
    main = project.programs[0].name
    for c, ours in zip(cases, results):
        theirs = runner.run(c, execs=ours.execs)
        problems = compare(ours, theirs, c.files)
        if problems:
            disagreements.append({"case": c.name, "reason": c.reason, "problems": problems})
            continue
        seen |= {line for name, line in theirs.lines if name == main}
        ways |= ours.branches
        for key in ours.findings:
            shown.setdefault(key, c.name)
        row = {**case_to_json(c), "expected": outcome_to_json(theirs), "matters": matters(ex, ours),
               "lines": ranges({line for name, line in theirs.lines if name == main})}
        if ours.execs:
            row["execs"] = calls_to_json(ours.execs)
        rows.append(row)
    lines = runner.universe(project.sources[0], main)
    missing = [{"line": ex.statements[i].line, "file": Path(ex.statements[i].file).name, "verb": ex.statements[i].verb, "way": way_text(w)}
               for i, w in sorted(report.all_branches - ways, key=lambda x: (ex.statements[x[0]].line, str(x[1])))]
    tested = result.total - result.unreached
    return {
        "format": FORMAT, "program": main, "source": project.source.name, "dialect": project.dialect,
        "sha256": hashlib.sha256(project.source.read_bytes()).hexdigest(),
        "coverage": {"lines": len(lines), "lines_hit": len(lines & seen), "missed_lines": sorted(lines - seen),
                     "branches": len(report.all_branches), "branches_hit": len(ways & report.all_branches), "missing": missing},
        "mutants": {"possible": result.possible, "tried": result.total, "total": tested, "caught": tested - len(result.survivors),
                    "survivors": [{"line": m.stmt.line, "verb": m.stmt.verb, "what": m.what} for m in result.survivors]} if strong else None,
        "findings": [{"kind": k[0], "line": ex.statements[k[1]].line, "text": text, "case": shown.get(k, "")} for k, (text, _) in report.findings.items()],
        "layouts": {**{name: [[o, s, n or "FILLER", picture(t)] for o, s, t, n in shape.fields] for name, shape in sorted(ex.shapes.items())},
                    **online_layouts(ex)},
        "aid": ex.aid, "areas": areas_shown(project, rows),
        "files": {name: [shape.entry.organization, shape.low, shape.high] for name, shape in sorted(ex.shapes.items())},
        "stubs": sorted(stubs), "cases": rows, "disagreements": disagreements,
    }


def picture(t: Type) -> list[Any]:
    """What it takes to read a number back; empty for anything else."""
    return [t.usage, t.digits, t.scale, t.signed, t.sign_leading, t.sign_separate] if t.kind == NUM else []


def number_text(data: bytes, numeric: list[Any]) -> str | None:
    """1234.50 for the bytes of a numeric field, None if they hold no number."""
    usage, digits, scale, signed, leading, separate = numeric
    t = Type(NUM, usage, digits, scale, signed, leading, separate)
    if usage not in ("DISPLAY", "COMP-3", "COMP", "COMP-5") or not V.valid(data, t):
        return None
    value, scale = V.read_number(data, t)
    text = str(abs(value)).rjust(max(scale, 0) + 1, "0")
    if scale > 0:
        text = text[:-scale] + "." + text[-scale:]
    elif scale < 0:
        text += "0" * -scale
    return ("-" if value < 0 else "") + text


def ranges(lines: set[int]) -> list[Any]:
    """1 2 3 7 becomes [1, 3] 7."""
    out: list[Any] = []
    for n in sorted(lines):
        if out and (out[-1][1] if isinstance(out[-1], list) else out[-1]) == n - 1:
            out[-1] = [out[-1][0], n] if isinstance(out[-1], list) else [out[-1], n]
        else:
            out.append(n)
    return out


def online_layouts(ex: Explorer) -> dict[str, list[Any]]:
    """Names for the bytes of the screen and of the communication area."""
    if not ex.cics:
        return {}
    out: dict[str, list[Any]] = {"COMMAREA": []}
    at = 0
    for item in ex.area:
        out["COMMAREA"] += [[at + o, s, n or "FILLER", picture(t)] for o, s, t, n in _elementary(item, -item.offset)]
        at += item.size
    layout = ex.programs[0].layouts[ex.dialect.name]
    for s in ex.statements.values():
        if s.verb == "EXEC" and s.a["command"] == "RECEIVE MAP" and "SCREEN" not in out:
            item = layout.find(s.a["options"]["INTO"])
            if item is not None:
                out["SCREEN"] = [[o, z, n or "FILLER", picture(t)] for o, z, t, n in _elementary(item, -item.offset)]
    return out


def areas_shown(project: Project, rows: list[Any]) -> dict[str, Any]:
    """Fields of what each kind of EXEC shows."""
    out: dict[str, Any] = {}
    for row in rows:
        for c in calls_from_json(row.get("execs", [])):
            for name in c.names:
                if name in ("FROM", "COMMAREA") and f"{c.command} {name}" not in out:
                    out[f"{c.command} {name}"] = _area_layout(project, c, name)
    return out


def way_text(way: Any) -> str:
    if isinstance(way, tuple):
        return f"loop {'ends' if way[1] else 'goes on'}"
    return {True: "true", False: "false", "on": "phrase taken", "not": "phrase not taken", "other": "WHEN OTHER",
            "end": "not found"}.get(way, f"choice {way + 1}" if isinstance(way, int) else str(way))


def matters(ex: Explorer, result: Any) -> list[str]:
    """Input fields that took part in a decision of this case."""
    names: set[str] = set()
    named = online_layouts(ex)
    layer = result.layer
    if layer is None:
        return []
    for d in layer.path:
        if d.kind == "pin":
            continue
        for variable in d.formula.names():
            if variable not in layer.variables:
                continue
            source, offset = layer.variables[variable]
            if source[0] == "file":
                shape = ex.shapes.get(source[1])
                for o, s, _, name in shape.fields if shape else ():
                    if o <= offset < o + s:
                        names.add(f"{source[1]}[{source[2] + 1}].{name or 'FILLER'}")
            elif source[0] == "status":
                names.add(f"{source[1]} {source[2]} #{source[3]}")
            elif source[0] == "answer":
                names.add(f"{source[1]} #{source[3]}")
            elif source[0] == "stdin":
                names.add(f"input line {source[1] + 1}")
            elif source[0] == "arg":
                names.add(f"argument {source[1] + 1}")
                if named and source[1] == 1:
                    names.add("COMMAREA." + field_at(named["COMMAREA"], offset)[0])
            elif source[:2] == ("reply", "SCREEN"):
                names.add(f"SCREEN {source[2]}." + field_at(named.get("SCREEN", []), offset)[0])
            else:
                names.add(" ".join(map(str, source[1:3])))
    return sorted(names)


# --------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------


@dataclass(slots=True)
class Failure:
    case: str
    reason: str
    differences: list[str]


def check(project: Project, suite: dict[str, Any], work: Path, say: Say = lambda text: None) -> list[Failure]:
    """Run the current program on a recorded suite under GnuCOBOL."""
    ex = project.explorer(seconds=0)
    runner = project.runner(work, ex.shapes, set(suite.get("stubs", ())))
    runner.build()
    out = []
    for row in suite["cases"]:
        case, expected = case_from_json(row), outcome_from_json(row["expected"])
        calls = calls_from_json(row.get("execs", []))
        got = runner.run(case, execs=calls)
        problems = differences(expected, got, suite, calls, project)
        if problems:
            out.append(Failure(case.name, case.reason, problems))
        say(f"{case.name} {'differs' if problems else 'ok'}")
    return out


def field_at(layout: list[Any], offset: int) -> tuple[str, int, int, list[Any]]:
    for o, s, name, numeric in layout:
        if o <= offset < o + s:
            return name, o, s, numeric
    return f"byte {offset + 1}", offset, 1, []


def show(data: bytes) -> str:
    return repr(data.decode("latin-1")) if all(32 <= c < 127 for c in data) else "X'" + data.hex().upper() + "'"


def record_differences(name: str, layout: list[Any], expected: list[bytes] | None, got: list[bytes] | None, limit: int = 4) -> list[str]:
    if expected == got:
        return []
    if expected is None or got is None:
        return [f"{name}: expected {'no file' if expected is None else f'{len(expected)} records'}, "
                f"got {'no file' if got is None else f'{len(got)} records'}"]
    out = []
    if len(expected) != len(got):
        out.append(f"{name}: expected {len(expected)} records, got {len(got)}")
    for n, (a, b) in enumerate(zip(expected, got), 1):
        k = 0
        while k < max(len(a), len(b)) and len(out) < limit:
            if a[k : k + 1] == b[k : k + 1]:
                k += 1
                continue
            label, start, size, numeric = field_at(layout, k)
            old, new = a[start : start + size], b[start : start + size]
            if old.rstrip() != new.rstrip():
                old, new = old.rstrip(b" ") or b" ", new.rstrip(b" ") or b" "
            texts = [number_text(x, numeric) if numeric else None for x in (a[start : start + size], b[start : start + size])]
            if texts[0] == texts[1]:
                texts = [None, None]  # same number, other bytes
            where = f"{name} record {n}, {label}" if len(expected) > 1 or "EXEC" not in name else f"{name} {label}"
            out.append(f"{where}: expected {texts[0] or show(old)}, got {texts[1] or show(new)}")
            k = start + size
    return out


def differences(expected: Outcome, got: Outcome, suite: dict[str, Any], calls: list[Call], project: Project | None = None) -> list[str]:
    out = []
    if (expected.ending, expected.code) != (got.ending, got.code):
        if got.ending == "desync":
            out.append(f"after {len(got.seen)} EXEC statements the program issues a different one")
        else:
            out.append(f"ends with {got.ending} {got.code}, expected {expected.ending} {expected.code}"
                       + (f" ({got.stderr.strip().splitlines()[-1][:160]})" if got.stderr.strip() and got.ending == "fault" else ""))
    if expected.stdout != got.stdout:
        n = next((k for k, (a, b) in enumerate(zip(expected.stdout, got.stdout)) if a != b), min(len(expected.stdout), len(got.stdout)))
        a = show(expected.stdout[n]) if n < len(expected.stdout) else "nothing"
        b = show(got.stdout[n]) if n < len(got.stdout) else "nothing"
        out.append(f"output line {n + 1}: expected {a}, got {b}")
    for name, records in expected.files.items():
        out += record_differences(name, suite["layouts"].get(name, []), records, got.files.get(name))
    for n, (a, b) in enumerate(zip(expected.seen, got.seen)):
        if a == b:
            continue
        call, start = calls[n], 0
        for name, area in zip(call.names, call.before):
            old, new = a[start : start + len(area)], b[start : start + len(area)]
            start += len(area)
            if old != new:
                layout = _area_layout(project, call, name)
                out += record_differences(f"{call.command} ({ordinal(n + 1)} EXEC), {name}", layout, [old], [new], limit=6)
        break  # what follows depends on it
    for n, (a, b) in enumerate(zip(expected.args, got.args), 1):
        if a != b and not expected.seen:
            out.append(f"argument {n}: expected {show(a[:60])}, got {show(b[:60])}")
    return out


def _area_layout(project: Project | None, call: Call, name: str) -> list[Any]:
    """Fields of an EXEC area. Maps are redefined; the named view wins."""
    if project is None:
        return []
    layout = project.programs[0].layouts.get(project.dialect)
    for s in program_statements(project.programs[:1]):
        if s.verb == "EXEC" and f"{s.a['kind']} {s.a['command']}" == call.command and isinstance((s.a.get("options") or {}).get(name), Ref):
            item: Item | None = layout.find(s.a["options"][name]) if layout is not None else None
            if item is None:
                continue
            views = [item]
            if item.entry.redefines:
                views += [r.root for r in layout.records if r.root.name == item.entry.redefines]
            rows: list[Any] = []
            for v in views:
                known = list(rows)
                rows += [[o, z, n, picture(t)] for o, z, t, n in _elementary(v, -v.offset)
                         if n and not any(o < a + b and a < o + z for a, b, *_ in known)]
            return rows
    return []


def save(suite: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(suite, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def load(path: Path) -> dict[str, Any]:
    suite = json.loads(path.read_text(encoding="utf-8"))
    if suite.get("format") != FORMAT:
        raise ValueError(f"{path}: unknown suite format {suite.get('format')}")
    return suite


__all__ = ["ParseError", "Project", "SourceError", "check", "generate", "load", "save"]
