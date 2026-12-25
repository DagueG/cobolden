"""Search for a small set of inputs that takes every branch of a program."""

from __future__ import annotations

import gc
import heapq
import random
import re
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from . import terms
from . import values as V
from .ast import FileEntry, ProcRef, Program, Ref, Stmt
from .cases import Case, FileInput, Result
from .concolic import Decision, Layer, traced
from .files import Dataset, Disk, Handle, settle
from .layout import ALNUM, ALPHA, GROUP, IBM, NEDIT, NUM, Dialect, Item, Type
from .machine import ENDLESS_TEXT, Fault, Machine, StepLimit, all_statements, default_bytes, temp
from .online import labels
from .samples import day, sample


class Abend(Exception):
    def __init__(self, code: int):
        super().__init__(f"abend {code}")
        self.code = code


@dataclass(slots=True)
class Shape:
    """How the records of a file are laid out, as the program reads them."""

    path: str
    entry: Any
    fields: list[tuple[int, int, Type, str]]  # offset, size, type, name
    low: int
    high: int
    keys: tuple[tuple[int, int], ...] = ()
    duplicates: tuple[bool, ...] = ()
    is_input: bool = False


@dataclass(slots=True)
class Report:
    kept: list[tuple[Case, Result]] = field(default_factory=list)
    statements: set[int] = field(default_factory=set)
    branches: set[tuple[int, Any]] = field(default_factory=set)
    all_statements: set[int] = field(default_factory=set)
    all_branches: set[tuple[int, Any]] = field(default_factory=set)
    uses: set[tuple[int, str, int, int]] = field(default_factory=set)
    decided: set[Any] = field(default_factory=set)
    findings: dict[Any, tuple[str, Case]] = field(default_factory=dict)
    runs: int = 0
    solved: int = 0
    unsat: int = 0
    unknown: int = 0
    seconds: float = 0.0


def program_statements(programs: list[Program]) -> list[Stmt]:
    out: list[Stmt] = []
    for p in programs:
        for q in p.paragraphs:
            for sentence in q.sentences:
                out += all_statements(sentence.body)
        out += program_statements(p.nested)
    return out


def ways(s: Stmt) -> list[Any]:
    """Every way a statement can go."""
    a = s.a
    if s.verb == "IF":
        return [True, False]
    if s.verb == "EVALUATE":
        return [*range(len(a["whens"])), "other"]
    if s.verb == "SEARCH":
        return [*range(len(a["whens"])), "end"]
    if s.verb == "GO" and a["depending"] is not None:
        return [*range(1, len(a["targets"]) + 1), 0]
    if s.verb == "PERFORM":
        if a["varying"]:
            return [(k, w) for k in range(len(a["varying"])) for w in (True, False)]
        if a["until"] is not None:
            return [(0, True), (0, False)]
        return []
    if a.get("on") is not None or a.get("not_on") is not None:
        return ["on", "not"]
    return []


class Explorer:
    def __init__(self, programs: list[Program], dialect: Dialect = IBM, seconds: float = 60, max_runs: int = 10**9,
                 max_records: int = 3, seeds: list[Case] | None = None, hooks: dict[str, Any] | None = None,
                 log: Callable[[str], None] | None = None):
        self.programs, self.dialect = programs, dialect
        self.seconds, self.max_runs, self.max_records = seconds, max_runs, max_records
        self.seeds = seeds or []
        self.hooks = hooks or {}
        self.log = log or (lambda text: None)
        self.report = Report()
        statements = program_statements(programs)
        self.statements = {s.id: s for s in statements}
        self.report.all_statements = {s.id for s in statements if s.verb not in ("ENTRY",)}
        self.report.all_branches = {(s.id, w) for s in statements for w in ways(s)}
        self.queue: list[tuple[int, int, Case]] = []
        self.order = 0
        self.seen: set[str] = set()
        self.tried: dict[Any, int] = defaultdict(int)
        self.reached: dict[int, list[Case]] = defaultdict(list)  # statement -> cases that decided there
        self.blamed: dict[tuple[int, Any], dict[Any, Case]] = defaultdict(dict)  # (statement, way) -> by who set the flag
        self.recent: OrderedDict[str, Result] = OrderedDict()  # results are heavy: only the latest are kept
        self.hints: dict[tuple[Any, ...], Type] = {}
        self.max_steps = 200_000
        execs = sorted((s for s in statements if s.verb == "EXEC"), key=lambda s: s.id)
        self.has_execs = bool(execs)
        self.labels = [x.name for x in labels(statements)]
        self.cics = any(s.a["kind"] == "CICS" for s in execs)
        self.aid = 0
        self.shapes = self._shapes()
        self.reports = {path for path, shape in self.shapes.items() if shape.entry.printed}
        if self.cics:
            self._online_shapes(execs)
        self.pool: list[Case] = []  # every case that was run, for mutation testing
        self.by_way: dict[tuple[int, Any], tuple[int, Case]] = {}  # the fullest run that took each branch
        self.depth: dict[str, int] = {}  # case -> statements it runs
        self.random = random.Random(1)
        self.sources: dict[str, set[str]] = defaultdict(set)  # name -> those it is calculated from
        self.answers: dict[Any, None] = {}  # codes given by an EXEC in a case that was kept
        self.probed: dict[int, Stmt] = {}  # conditions to keep whole, by identity
        self.aims: set[tuple[int, Any]] = set()  # branches that lead to the statements of interest, see aim_at
        self.near: set[int] = set()

    # -- the program's files -----------------------------------------------

    def _shapes(self) -> dict[str, Shape]:
        m = Machine(self.programs, self.dialect)
        out: dict[str, Shape] = {}
        for p in self.programs:
            inst = m.instance(p)
            m.inst = inst
            m._initialise(inst)
            opened: dict[str, set[str]] = defaultdict(set)
            into: dict[str, list[Item]] = defaultdict(list)
            lines: dict[str, set[int]] = defaultdict(set)  # what is written to a file from storage
            records = {r.root.name: r for r in inst.layout.records if r.file}
            for s in program_statements([p]):
                if s.verb == "OPEN":
                    for mode, name in s.a["files"]:
                        opened[name].add(mode)
                elif s.verb in ("READ", "RETURN") and s.a["into"] is not None:
                    item = inst.layout.find(s.a["into"])
                    if item is not None:
                        into[s.a["file"]].append(item)
                elif s.verb in ("WRITE", "REWRITE") and s.a["from"] is not None and s.a["record"].name in records:
                    item = inst.layout.find(s.a["from"]) if isinstance(s.a["from"], Ref) else None
                    if item is not None:
                        into[records[s.a["record"].name].file].append(item)
                        lines[records[s.a["record"].name].file].add(id(item))
                elif s.verb == "MOVE" and isinstance(s.a["value"], Ref) and s.a["value"].name in records and not s.a["corr"]:
                    for ref in s.a["targets"]:
                        item = inst.layout.find(ref)
                        if item is not None and not ref.subs:
                            into[records[s.a["value"].name].file].append(item)
                if s.verb == "WRITE" and s.a["advancing"] is not None and s.a["record"].name in records:
                    f = p.files[records[s.a["record"].name].file]
                    f.printed = f.linage is None and f.organization in ("SEQUENTIAL", "LINE SEQUENTIAL")
            for f in p.files.values():
                if f.is_sort:
                    continue
                handle = Handle(f)
                path = handle.path(m)
                low, high = handle.sizes(m)
                roots = [r.root for r in inst.layout.records if r.file == f.name]
                if len(lines[f.name]) > 1 and not opened[f.name] & {"INPUT", "I-O"}:
                    into[f.name] = []  # a report: its lines do not have the same fields
                best = max([*roots, *(x for x in into[f.name] if x.size <= high)], key=lambda x: _detail(x))
                shape = Shape(path, f, _elementary(best, 0 if best.parent is None else -best.offset), low, high)
                shape.fields = [x for x in shape.fields if x[0] + x[1] <= high]
                if f.organization == "INDEXED":
                    shape.keys, shape.duplicates = handle.key_specs(m)
                shape.is_input = bool(opened[f.name] & {"INPUT", "I-O", "EXTEND"})
                if path in out:
                    old = out[path]
                    old.is_input |= shape.is_input
                    if len(shape.fields) > len(old.fields):
                        old.fields = shape.fields
                else:
                    out[path] = shape
        self.main = next(p for p in self.programs)
        self.linkage = []
        layout = m.instance(self.main).layout
        for _, name in self.main.using:
            root = next(r.root for r in layout.records if r.root.name == name)
            self.linkage.append(root)
        return out

    def _online_shapes(self, execs: list[Stmt]) -> None:
        """Files named in EXEC CICS, and the communication area."""
        layout = self.programs[0].layouts[self.dialect.name]
        m = Machine(self.programs, self.dialect)
        m.inst = m.instance(self.main)
        m._initialise(m.inst)
        for s in execs:
            options = s.a.get("options") or {}
            name = options.get("DATASET") or options.get("FILE")
            area, key = options.get("INTO") or options.get("FROM"), options.get("RIDFLD")
            if name is None or not isinstance(area, Ref) or key is None and s.a["command"] != "REWRITE":
                continue
            path = m.text(m.value(name)).decode("latin-1").strip()
            item = layout.find(area)
            if path in self.shapes or item is None or key is None or not path:
                continue
            fields = _elementary(item, -item.offset)
            key_item = layout.find(key)
            size = key_item.size
            offset = _key_offset(fields, key_item)
            entry = FileEntry(path, s.line, organization="INDEXED")
            self.shapes[path] = Shape(path, entry, fields, item.size, item.size, ((offset, size),), (False,), True)
        block = self.linkage[0]
        self.aid = next(x.offset for x in block.children if x.name == "EIBAID")
        self.calen = next(x for x in block.children if x.name == "EIBCALEN")
        parts: list[Item] = []
        for s in self.statements.values():
            if s.verb == "MOVE" and isinstance(s.a["value"], Ref) and s.a["value"].name == self.linkage[1].name:
                for ref in s.a["targets"]:
                    item = layout.find(ref)
                    if item is not None and item not in parts:
                        parts.append(item)
        if not parts and len(_elementary(self.linkage[1], 0)) > 2:
            parts = [self.linkage[1]]  # the program works in the area itself
        self.area = parts

    def first_online(self, aid: bytes, with_area: bool, records: int) -> Case:
        from .cics import group_sample

        case = self.first_files(records)
        area = (b"".join(group_sample(x) for x in self.area) or b" " * min(self.linkage[1].size, 100)) if with_area else b""
        block = bytearray(group_sample(self.linkage[0]))
        block[self.aid : self.aid + 1] = aid
        block[self.calen.offset : self.calen.offset + 2] = len(area).to_bytes(2, "big")
        case.args = [bytes(block), area]
        return case

    def record(self, shape: Shape, n: int) -> bytes:
        """A plausible record: valid numbers, keys numbered from 1."""
        data = bytearray(b" " * shape.high)
        for offset, size, t, name in shape.fields:
            is_key = any(offset < k + s and k < offset + size for k, s in shape.keys)
            data[offset : offset + size] = plausible(t, size, n if is_key else 1, is_key, name)
        for (source, offset, size), t in self.hints.items():
            if source[0] == "file" and source[1] == shape.path and offset + size <= len(data) and t.kind == NUM:
                if not _readable(bytes(data[offset : offset + size]), t):
                    is_key = any(offset < k + s and k < offset + size for k, s in shape.keys)
                    data[offset : offset + size] = plausible(t, size, n if is_key else 1, is_key)
        for k, (offset, size) in enumerate(shape.keys[:1]):
            if not data[offset : offset + size].strip():
                data[offset : offset + size] = b"%0*d" % (size, n)
        return bytes(data)

    def first_case(self, count: int) -> Case:
        case = self.first_files(count)
        for item in self.linkage:
            data = bytearray(b" " * item.size)
            for offset, size, t, name in _elementary(item, -item.offset):
                data[offset : offset + size] = plausible(t, size, 1, False, name)
            case.args.append(bytes(data))
        return case

    def first_files(self, count: int) -> Case:
        case = Case()
        first = 101 if self.cics else 1  # screens go back a page: leave room for smaller keys
        for path, shape in self.shapes.items():
            if shape.is_input:
                f = FileInput(shape.entry.organization, [self.record(shape, first + n) for n in range(count)], shape.keys, shape.duplicates,
                              shape.low, shape.high)
                f.tidy()
                case.files[path] = f
        return case

    def online(self, m: Machine) -> Any:
        """Attach CICS and DB2 when the program uses them."""
        if not self.has_execs:
            return None
        from .cics import Online

        m.labels = self.labels  # type: ignore[attr-defined]
        hook = Online(m)
        m.exec_hook = hook
        return hook

    def aim_at(self, wanted: set[int]) -> None:
        """Look first for ways to reach these statements."""
        inside: dict[int, tuple[Stmt, Any]] = {}  # statement -> the one it is nested in, and the way in
        calls: dict[str, list[Stmt]] = defaultdict(list)  # paragraph or section -> statements that go there
        homes: dict[int, tuple[str, str]] = {}

        def walk(body: list[Stmt], above: tuple[Stmt, Any] | None, home: tuple[str, str]) -> None:
            for s in body:
                if above is not None:
                    inside[s.id] = above
                homes[s.id] = home
                a = s.a
                blocks: list[tuple[Any, Any]] = [(a.get("then"), True), (a.get("else"), False), (a.get("body"), (0, False)), (a.get("on"), "on"),
                                                 (a.get("not_on"), "not"), (a.get("other"), "other")]
                if s.verb in ("EVALUATE", "SEARCH"):
                    blocks += [(b, k) for k, (_, _, b) in enumerate(a["whens"])]
                for block, way in blocks:
                    if isinstance(block, list):
                        walk(block, (s, way), home)
                if s.verb in ("PERFORM", "GO"):
                    for ref in (a.get("first"), a.get("target"), a.get("last"), *(a.get("targets") or ())):
                        if isinstance(ref, ProcRef):
                            calls[ref.name].append(s)

        for p in self.programs:
            for q in p.paragraphs:
                for sentence in q.sentences:
                    walk(sentence.body, None, (q.name, q.section))
        left, done = [self.statements[i] for i in wanted if i in self.statements], set(wanted)
        self.near = set(wanted)
        while left:
            s = left.pop()
            above = inside.get(s.id)
            if above is not None:
                self.aims.add((above[0].id, above[1]))
                self.near.add(above[0].id)
                nexts = [above[0]]
            else:
                nexts = [c for name in homes.get(s.id, ()) for c in calls.get(name, ())]
            for x in nexts:
                if x.id not in done:
                    done.add(x.id)
                    left.append(x)
        self.aims &= self.report.all_branches

    # -- one run -----------------------------------------------------------

    def run(self, case: Case) -> Result:
        disk = Disk()
        m = Machine(self.programs, self.dialect, disk, max_steps=self.max_steps)
        layer = Layer(m)
        m.faults = dict(case.faults)
        m.clock = dict(case.clock)
        for path, f in case.files.items():
            if not f.present:
                continue
            records: list[Any] = [traced(r, layer.input_cells(("file", path, n), r)) for n, r in enumerate(f.records)]
            if f.organization == "RELATIVE":
                records = list(zip(f.numbers, records))
            disk.files[path] = Dataset(f.organization, records, f.keys, f.duplicates, [], f.high, f.low)
        m.stdin = [traced(line, layer.input_cells(("stdin", n), line)) for n, line in enumerate(case.stdin)]
        args: list[Any] = []
        for k, data in enumerate(case.args):
            f = temp(data)
            if self.cics and k == 0:
                at = self.aid
                f.block.shadow = layer.input_cells(("arg", 0), data[at : at + 1], at)
                f.block.shadow = {at: f.block.shadow[0]}
                layer.typed({0: f.block.shadow[at]})
            else:
                f.block.shadow = layer.input_cells(("arg", k), data)
                if self.cics:
                    layer.typed(f.block.shadow)
            args.append(f if data else None)
        calls: list[Any] = []
        m.calls = calls  # type: ignore[attr-defined]
        m.case = case  # type: ignore[attr-defined]
        m.defaults = {}  # type: ignore[attr-defined]
        m.hooks = _Hooks(self.hooks, layer, case, calls)  # type: ignore[assignment]
        online = self.online(m)
        if self.probed:
            test = m.test

            def probing(c: Any) -> bool:
                s = self.probed.get(id(c))
                if s is not None and len(layer.probes) < 200:
                    layer.probe(s, c, test)
                return test(c)

            m.test = probing  # type: ignore[method-assign]
        ending, detail, code = "normal", "", 0
        try:
            code = m.run(self.main.name, args)
        except Abend as x:
            ending, detail, code = "abend", str(x), x.code
        except Fault as x:
            ending, detail = "fault", x.kind + ": " + x.message
            layer.finding(x.kind, x.message, m.stmt)
        except StepLimit as x:
            ending, detail = "loop", str(x)
        if ending != "normal":
            if m._line:
                m.stdout.append(m._line)
            m.close_all()
        settle(disk, self.reports)
        self.report.runs += 1
        if online is not None:
            detail = detail or online.ending
        result = Result(ending, detail, code, m.stdout, disk.files, [layer.snapshot(a) if a else b"" for a in args], m.covered, m.branches, path=layer.path,
                        events=layer.events, layer=layer, findings=layer.findings, calls=calls,
                        execs=online.log if online is not None else [], defaults=m.defaults)  # type: ignore[attr-defined]
        result.undefined, result.uses = m.undefined, m.uses
        result.decided = {(d.site, d.way) for d in layer.path if d.kind != "pin"}
        for key, t in layer.hints.items():
            self.hints.setdefault((key[0][:2] if key[0][0] == "file" else key[0], key[1], key[2]), t)
        return result

    # -- search ------------------------------------------------------------

    def push(self, case: Case, priority: int) -> None:
        digest = case.digest()
        if digest not in self.seen:
            self.seen.add(digest)
            self.order += 1
            heapq.heappush(self.queue, (priority, self.order, case))

    def explore(self) -> Report:
        report, started = self.report, time.time()
        self.deadline = started + self.seconds
        gc.collect()
        gc.freeze()  # the syntax tree is there to stay
        for seed in self.seeds:
            self.push(seed, 0)
        if self.cics:
            self.run(self.first_online(b"'", True, 1))
            for area, count in ((True, 1), (False, 1), (True, 0), (True, 3)):
                self.push(self.first_online(b"'", area, count), 0)
        else:
            self.run(self.first_case(1))  # only to learn how the program reads its input
            for count in (1, 2, 0):
                self.push(self.first_case(count), 0)
        rounds = quiet = stale = best = 0
        spent = 0
        rota: deque[tuple[int, Any]] = deque()
        rotb: deque[tuple[int, Any]] = deque()
        while time.time() < self.deadline and report.runs < self.max_runs:
            if report.runs % 200 == 0:
                gc.collect()  # results and formulas point at each other
            if report.branches >= report.all_branches and report.statements >= report.all_statements and (not self.queue or quiet >= 15):
                break
            if not self.queue:
                if self._goals():
                    continue
                if stale >= 3:
                    break
                before = len(report.branches)
                stale = stale + 1 if before == best else 0
                best = before
                self._again_from_the_pool(rounds)
                rounds += 1
                continue
            if quiet >= 15 and spent < (0.7 if self.aims - report.branches else 0.4) * self._work():
                # The easy flips no longer bring anything: chase the flags,
                # one missing branch after the other, within a share of the
                # work. Counting work and not seconds makes runs repeatable.
                began, count = self._work(), len(report.branches)
                for goals, chase, share in ((rota, self._flags, 60), (rotb, self._pursue, 400)):
                    before = self._work()
                    for _ in range(len(report.all_branches)):
                        if not goals:
                            goals.extend(self._by_promise())
                            if not goals:
                                break
                        goal = goals.popleft()
                        if goal not in report.branches and chase(*goal) or self._work() - before > share:
                            break
                spent += self._work() - began
                quiet = 0 if len(report.branches) > count else 10
                self._cross()
                if not self.queue:
                    continue
            _, _, case = heapq.heappop(self.queue)
            covered = len(report.branches)
            result = self.run(case)
            self.remember(case.digest(), result)
            new = self._keep(case, result)
            quiet = 0 if len(report.branches) > covered else quiet + 1
            self.pool.append(case)
            self.depth[case.digest()] = len(result.covered)
            self._expand(case, result, new)
        gc.unfreeze()
        self._minimise()
        report.seconds = time.time() - started
        return report

    def _keep(self, case: Case, result: Result) -> bool:
        report = self.report
        if result.undefined or result.ending == "loop":
            # Not a test, but a step towards one.
            at = result.layer.m.stmt
            if result.ending == "loop" and at is not None and not result.undefined and ENDLESS_TEXT not in result.detail:
                report.findings.setdefault(("endless", at.id, ""), ("the program may never end", case))
            fresh = result.decided - report.decided
            report.decided |= result.decided
            self._remember_ways(case, result)
            return bool(fresh)
        fresh_statements = result.covered - report.statements
        fresh_branches = result.branches - report.branches
        fresh_findings = {k for k in result.findings if k not in report.findings}
        fresh_uses = result.uses - report.uses
        report.uses |= result.uses
        report.statements |= result.covered
        report.branches |= result.branches
        for k in fresh_findings:
            report.findings[k] = (result.findings[k], case)
        fresh_decisions = result.decided - report.decided
        report.decided |= result.decided
        self._remember_ways(case, result)
        if fresh_statements or fresh_branches or fresh_findings or fresh_uses:
            report.kept.append((case, slim(result)))
            self.log(f"run {report.runs:4}  statements {len(report.statements)}/{len(report.all_statements)}  "
                     f"branches {len(report.branches & report.all_branches)}/{len(report.all_branches)}  {case.reason}")
            return True
        return bool(fresh_decisions)

    def _remember_ways(self, case: Case, result: Result) -> None:
        report = self.report
        for key in result.branches:
            if key not in self.by_way or len(result.covered) > self.by_way[key][0]:
                self.by_way[key] = len(result.covered), case
        for sid in {sid for sid, _ in result.branches}:
            bucket = self.reached[sid]
            if len(bucket) >= 10:
                del bucket[5]  # the first five and the last five
            bucket.append(case)
        for key, marks in result.layer.blame.items():
            # The steps count too: one paragraph may check many fields, and
            # getting further with the same complaint is progress.
            signature = marks
            known = self.blamed[key]
            if key not in report.all_branches or (key[0], not key[1]) in report.branches and isinstance(key[1], bool):
                continue
            if signature not in known and len(known) < 80:
                known[signature] = case

    def _expand(self, case: Case, result: Result, new: bool) -> None:
        self._mutate(case, result, new)
        done = set()
        for i, d in enumerate(result.path):
            if time.time() > self.deadline:
                break
            if d.kind == "pin":
                for name, formula in d.edges:
                    if self.tried["index", d.site, name] < 1:
                        self.tried["index", d.site, name] += 1
                        solved = self.solve(case, result, i, formula)
                        if solved is not None:
                            solved.reason = f"{place(d.stmt)}: {d.site[-1]} {name}"
                            self.push(solved, 2)
                continue
            target = (d.site, not d.way)
            if target in done:
                continue
            seen = target in self.report.decided
            if seen or self.tried[target] >= 3:
                continue
            done.add(target)
            self.tried[target] += 1
            solved = self.solve(case, result, i)
            if solved is not None:
                early = 1 if self.aims and (d.stmt is None or d.stmt.id not in self.near) else 0
                self.push(solved, (1 if d.kind == "branch" else 3) + early)

    def _goals(self) -> bool:
        """The easy work is done: aim at each branch still missing, from every
        run that came close to it."""
        report = self.report
        missing = report.all_branches - report.branches
        pushed = False
        if not self.tried["grow"]:
            self.tried["grow"] = 1
            self._grow()
            pushed = bool(self.queue)
        for sid, way in sorted(missing, key=str):
            pushed |= self._flags(sid, way)
        if pushed:
            return True
        for sid, way in sorted(missing, key=str):
            for case in self.reached.get(sid, []):
                if time.time() > self.deadline:
                    return pushed
                if self.tried["done", sid, way, case.digest()]:
                    continue
                self.tried["done", sid, way, case.digest()] = 1
                result = self.again(case)
                for i, d in enumerate(result.path):
                    key = ("goal", sid, way, case.digest(), i)
                    near = d.stmt is not None and d.stmt.id == sid
                    if not near and (self.tried["far", sid, way] > 40 or d.kind == "pin"):
                        continue
                    if self.tried[key] or time.time() > self.deadline:
                        continue
                    self.tried[key] += 1
                    if not near:
                        self.tried["far", sid, way] += 1
                    relax = near and self.tried["relaxed", sid, way] < 12
                    solved = self.solve(case, result, i, relax=relax)
                    if relax:
                        self.tried["relaxed", sid, way] += 1
                    if solved is not None:
                        before = len(self.queue)
                        self.push(solved, 2 if near else 4)
                        pushed |= len(self.queue) > before
        return pushed

    def _flags(self, sid: int, way: Any) -> bool:
        """Turn the decisions that led to the flag a missing branch tests."""
        pushed = False
        for (other, taken), cases in list(self.blamed.items()):
            if other != sid or taken == way:
                continue
            attempts = 0
            for signature, case in sorted(cases.items(), key=lambda x: -max((steps for steps, _ in x[0]), default=0)):
                key = ("blame", sid, way, signature)
                if self.tried[key] or time.time() > self.deadline:
                    continue
                attempts += 1
                if attempts > 1:
                    break  # the one that got furthest first, more next time
                self.tried[key] = 1
                result = self.again(case)
                for steps, _ in result.layer.blame.get((sid, taken), ()):
                    found = 0
                    for i in range(min(steps, len(result.path)) - 1, -1, -1):
                        if result.path[i].kind == "pin":
                            continue
                        solved = self.solve(case, result, i)
                        if solved is not None:
                            before = len(self.queue)
                            self.push(solved, -1)
                            pushed |= len(self.queue) > before
                            found += 1
                        if found >= 2 or i < steps - 6:
                            break
        return pushed

    def _by_promise(self) -> list[tuple[int, Any]]:
        """Missing branches in program order, one of each statement at a time."""
        by_statement: dict[int, list[Any]] = defaultdict(list)
        missing = self.aims - self.report.branches or self.report.all_branches - self.report.branches
        for sid, way in sorted(missing, key=lambda x: (x[0], isinstance(x[1], str), str(x[1]).zfill(4))):
            by_statement[sid].append(way)
        order = sorted(by_statement)
        out = []
        for turn in range(max(map(len, by_statement.values()), default=0)):
            out += [(sid, by_statement[sid][-1 - turn]) for sid in order if turn < len(by_statement[sid])]
        return out

    def _pursue(self, sid: int, way: Any) -> None:
        """One field after the other. A screen with thirty checks sends its
        good news only when every field is right, so the search corrects the
        complaint the statement saw, runs again, and takes on the next."""

        def taken(result: Result) -> list[Any]:
            return [w for s, w in result.branches if s == sid]

        def rank(ways: list[Any]) -> int:
            """The further down an EVALUATE, the more tests before it held."""
            goal = place_of(way)
            return max((x for x in map(place_of, ways) if x <= goal), default=-1)

        def place_of(w: Any) -> int:
            return w if type(w) is int else 1000 if w == "other" else 0

        start = [c for (s, w), (_, c) in self.by_way.items() if s == sid and place_of(w) <= place_of(way)]
        start = [c for c in start if not self.tried["pursued", sid, way, c.digest()]]
        if not start:
            return
        results = [(c, self.again(c)) for c in start[-6:]]
        case, result = max(results, key=lambda x: (rank(taken(x[1])), len(x[1].covered)))
        self.tried["pursued", sid, way, case.digest()] = 1

        def stand(result: Result) -> tuple[int, Any]:
            """How far down we are, and which statement set the flag."""
            ways = taken(result)
            last = max(ways, key=lambda w: rank([w]), default=None)
            return rank(ways), result.layer.decisive.get((sid, last), (0, -1))[1]

        visited = {stand(result)}
        for _ in range(150):
            here = stand(result)
            wrong = [w for w in taken(result) if w != way]
            marks = [result.layer.decisive[sid, w] for w in wrong if (sid, w) in result.layer.decisive]
            best: tuple[int, Case, Result] | None = None
            for steps, _writer in sorted(set(marks), reverse=True):
                for i in range(min(steps, len(result.path)) - 1, max(-1, steps - 13), -1):
                    if result.path[i].kind == "pin":
                        continue
                    if time.time() > self.deadline:
                        return
                    solved = self.solve(case, result, i)
                    if solved is None or solved.digest() in self.seen:
                        continue
                    self.seen.add(solved.digest())
                    other = self.run(solved)
                    self.pool.append(solved)
                    self.depth[solved.digest()] = len(other.covered)
                    if self._keep(solved, other):
                        self.seen.discard(solved.digest())
                        self.push(solved, 1)  # worth a full look later
                    if way in taken(other):
                        return
                    there = stand(other)
                    if there in visited or there[0] < here[0]:
                        continue
                    if best is None or there[0] > best[0]:
                        best = there[0], solved, other
                    if there[0] > here[0]:
                        break
                if best is not None and best[0] > here[0]:
                    break
            if best is None:
                return
            _, case, result = best
            visited.add(stand(result))

    def again(self, case: Case) -> Result:
        """The full result of a case, run again if it was let go."""
        digest = case.digest()
        result = self.recent.get(digest)
        if result is None:
            result = self.run(case)
            self.remember(digest, result)
        self.recent.move_to_end(digest)
        return result

    def remember(self, digest: str, result: Result) -> None:
        self.recent[digest] = result
        if len(self.recent) > 24:
            self.recent.popitem(last=False)

    # -- changing the shape of the input -----------------------------------

    def _mutate(self, case: Case, result: Result, new: bool) -> None:
        priority = 2 if new else 6
        if self.has_execs and new:
            # The same answer to a later turn: the end of the data after some data.
            for (command, family, n) in case.faults:
                if family == "CICS":
                    answer = tuple(sorted((f, v) for (c, f, k), v in case.faults.items() if (c, k) == (command, n)))
                    self.answers.setdefault((command, answer), None)
            turns: dict[str, int] = defaultdict(int)
            for call in result.execs:
                turns[call.command.partition(" ")[2].replace(" ", "-")] += 1
            for command, answer in self.answers:
                n = turns.get(command, 0)
                mark = "later", command, answer, frozenset(result.branches)
                if n < 2 or self.tried[mark] or any((command, family, n) in case.faults for family, _ in answer):
                    continue
                self.tried[mark] += 1
                other = case.copy()
                other.faults |= {(command, family, n): value for family, value in answer}
                other.reason = f"{command} {n} answers {answer[0][1]}"
                self.push(other, priority)
        for e in result.events:
            if e.kind == "accept":
                if len(case.stdin) < 6 and self.tried["stdin", len(case.stdin), e.stmt.id] < 2:
                    self.tried["stdin", len(case.stdin), e.stmt.id] += 1
                    item = e.data["item"]
                    other = case.copy()
                    line = bytearray(b" " * e.data["size"])
                    if item is not None:
                        for offset, size, t, name in _elementary(item, -item.offset):
                            line[offset : offset + size] = plausible(t, size, 1, False, name)
                    other.stdin.append(bytes(line))
                    self.push(other, 0)
                continue
            path = e.data["file"]
            f = case.files.get(path)
            shape = self.shapes.get(path)
            if f is None or shape is None or not f.present:
                continue
            key = (e.kind, e.stmt.id if e.stmt else 0, path, len(f.records))
            if self.tried[key] >= (3 if new else 1):
                continue
            self.tried[key] += 1
            if e.kind == "end" and len(f.records) < self.max_records:
                other = case.copy()
                n = len(f.records) + 1
                other.files[path].records.append(self.record(shape, n))
                if f.records:
                    twin = case.copy()
                    twin.files[path].records.append(self._next_key(shape, f.records[-1], n))
                    twin.files[path].tidy()
                    self.push(twin, priority)
                other.files[path].tidy()
                self.push(other, priority)
            elif e.kind == "missing" and len(f.records) < self.max_records + 3:
                other = case.copy()
                record = bytearray(self.record(shape, len(f.records) + 1))
                record[e.data["offset"] : e.data["offset"] + e.data["size"]] = e.data["key"]
                other.files[path].records.append(bytes(record))
                other.files[path].tidy()
                other.reason = f"record added to {path}"
                self.push(other, 1)
            elif e.kind == "found":
                other = case.copy()
                o, s = e.data["offset"], e.data["size"]
                other.files[path].records = [r for r in f.records if r[o : o + s] != e.data["key"]]
                other.files[path].tidy()
                other.reason = f"record removed from {path}"
                self.push(other, 1)

    def _work(self) -> int:
        report = self.report
        return 4 * report.runs + report.solved + report.unsat + report.unknown

    def _cross(self) -> None:
        """An online task depends on the key, the screen and what the last
        task left. Runs that differ in one of them are worth mixing."""
        kept = [c for c, _ in self.report.kept if c.args and c.args[0]]
        if not self.cics or len(kept) < 3:
            return
        for _ in range(3):
            a, b, c = self.random.sample(kept, 3)
            other = a.copy()
            block = bytearray(other.args[0])
            block[self.aid] = b.args[0][self.aid]
            other.args[0] = bytes(block)
            for key, data in c.replies.items():
                if key[0] == "SCREEN":
                    other.replies[key] = data
            other.reason = "a mix of other tests"
            self.push(other, 0)

    def _again_from_the_pool(self, rounds: int) -> None:
        """Nothing left to try: forget what was tried and start over from
        other runs, those that went furthest first."""
        self.tried.clear()
        order = sorted(self.pool, key=lambda c: -self.depth.get(c.digest(), 0))
        picked = order[rounds * 4 : rounds * 4 + 4] + self.random.sample(self.pool, min(4, len(self.pool)))
        for case in picked:
            if time.time() > self.deadline:
                break
            result = self.again(case)
            self._mutate(case, result, True)
            for sid in {sid for sid, _ in result.branches}:
                self.reached[sid].append(case)
        self._grow(picked[:3])

    def _grow(self, cases: list[Case] | None = None) -> None:
        """Long files, for page breaks, totals and tables that fill up."""
        richest = list(cases or [c for c, _ in sorted(self.report.kept, key=lambda x: -len(x[1].covered))[:3]])
        if self.aims - self.report.branches:
            close = sorted((x for key, x in self.by_way.items() if key[0] in self.near), key=lambda x: -x[0])
            richest += [c for c in {c.digest(): c for _, c in close}.values() if all(c is not x for x in richest)][:4]
        for case in richest:
            for path, f in case.files.items():
                shape = self.shapes.get(path)
                if shape is None or not f.records or not f.present:
                    continue
                for count in (12, 60):
                    other = case.copy()
                    records = other.files[path].records
                    while len(records) < count:
                        records.append(self._next_key(shape, records[-1], len(records) + 1))
                    other.files[path].tidy()
                    other.reason = f"{count} records in {path}"
                    self.push(other, 3)
                if self.cics and shape.keys:
                    other = case.copy()
                    records = other.files[path].records
                    for _ in range(25):
                        records.insert(0, self._next_key(shape, records[0], len(records) + 1, -1))
                    other.files[path].tidy()
                    other.reason = f"25 records before in {path}"
                    self.push(other, 1 if self.aims else 3)

    @staticmethod
    def _next_key(shape: Shape, record: bytes, n: int, step: int = 1) -> bytes:
        """The same record again, with the next key when keys are unique."""
        if not shape.keys:
            return record
        offset, size = shape.keys[0]
        key = record[offset : offset + size]
        if key.isdigit():
            key = b"%0*d" % (size, (int(key) + step) % 10**size)
        else:
            key = bytes((*key[:-1], max(33, min(key[-1] + step, 126))))
        return record[:offset] + key + record[offset + size :]

    # -- solving -----------------------------------------------------------

    def solve(self, case: Case, result: Result, i: int, target: Any = None, relax: bool = False) -> Case | None:
        """A case that follows the path up to step i and turns there."""
        layer: Layer = result.layer
        if target is None:
            target = terms.Not(result.path[i].formula)
        prefix = result.path[:i]
        strict = [d.formula for d in prefix]
        loose = [d.formula for d in prefix if d.kind == "branch"]
        for constraints, wide in ((strict, False), (loose, False), (loose, True)):
            model = self._check(layer, target, constraints, wide)
            if model is not None:
                self.report.solved += 1
                return self._apply(case, result, model, result.path[i])
        # Some earlier turns forbid this one: "up to 5 days" was taken, and
        # "over 30" is wanted. Give those up and see where the run goes.
        # That is a gamble, so once or twice for each turn.
        d = result.path[i]
        if not relax:
            if d.kind != "branch" or (d.site, not d.way) in self.report.decided or self.tried["relax", d.site, d.way] >= 2:
                return None
            self.tried["relax", d.site, d.way] += 1
        for _ in range(3):
            core: list[int] = []
            model = self._check(layer, target, loose, False, core)
            if model is not None:
                self.report.solved += 1
                return self._apply(case, result, model, result.path[i])
            if not core:
                break
            dropped = set(core)
            loose = [c for c in loose if id(c) not in dropped]
        return None

    def _check(self, layer: Layer, target: Any, constraints: list[Any], wide: bool, core: list[int] | None = None) -> dict[str, int] | None:
        """Values that satisfy target and constraints. When there are none and
        ``core`` is given, it receives the constraints that clash."""
        needed = set(target.names())
        pool = [(c, c.names()) for c in (*constraints, *layer.definitions)]
        chosen = []
        changed = True
        while changed:
            changed = False
            rest = []
            for c, names in pool:
                if names & needed:
                    chosen.append(c)
                    if not names <= needed:
                        needed |= names
                        changed = True
                else:
                    rest.append((c, names))
            pool = rest
        script = layer.script
        inside: set[int] = set()

        def written(c: Any) -> str:
            text, deeper = script.text(c)
            inside.update(deeper)
            return text

        lines = [f"(assert {written(target)})"]
        marks: dict[str, Any] = {}
        mine = {id(c) for c in constraints} if core is not None else ()
        for n, c in enumerate(chosen):
            if id(c) in mine:
                marks[f"c{n}"] = c
                lines.append(f"(assert (! {written(c)} :named c{n}))")
            else:
                lines.append(f"(assert {written(c)})")
        names = sorted(needed)
        variables = {name: f"v{terms.Int(name).uid}" for name in names}
        free, typed = [], []
        for name, v in variables.items():
            if name.startswith("!"):
                continue
            shape = layer.shapes.get(name)
            if shape is not None and not wide:
                lines.append(f"(assert {written(shape)})")
                if name in layer.typed_names:
                    typed.append(v)
            elif shape is not None or wide:
                lines.append(f"(assert (<= 0 {v} 255))")
            elif not name.startswith(("status|", "answer|")):
                lines.append(f"(assert (<= 32 {v} 126))")
                free.append(v)
        # Letters and digits when possible: people will read these tests.
        wishes = []
        if core is None and (free or typed):
            plain = " ".join(f"(or (<= 65 {v} 90) (<= 48 {v} 57) (= {v} 32))" for v in (*free, *typed))
            lines.append(f"(declare-const plain Bool)(assert (=> plain (and {plain} true)))")
            wishes.append("plain")
            if typed:
                lines.append(f"(declare-const keyed Bool)(assert (=> keyed (and {' '.join(f'(<= 32 {v})' for v in typed)} true)))")
                wishes.append("keyed")
        declared = sorted({*names, *(v for c in chosen for v in c.names()), *target.names(), *(
            v for name in names if name in layer.shapes for v in layer.shapes[name].names())})
        head = "(push)" + "".join(f"(declare-const v{terms.Int(name).uid} Int)" for name in declared)
        wanted = [(name, v) for name, v in variables.items() if not name.startswith("!")]
        values = f"(get-value ({' '.join(v for _, v in wanted)}))" if wanted else ""
        text = head + "".join(script.definitions(inside)) + "".join(lines)
        answer = ""
        try:
            for wish in (*wishes, ""):
                answer = terms.ask(text + (f"(check-sat-assuming ({wish}))" if wish else "(check-sat)")).strip()
                text = ""
                if answer != "unsat" or wish and terms.ask("(get-unsat-core)").strip() == "()":
                    break
            if answer == "sat":
                got = dict(_VALUE.findall(terms.ask(values))) if wanted else {}
                return {name: int(got[v].replace("(- ", "-").rstrip(")")) for name, v in wanted if v in got}
            if answer == "unsat":
                self.report.unsat += 1
                if core is not None:
                    core += [id(marks[x]) for x in terms.ask("(get-unsat-core)").strip().strip("()").split()]
            else:
                self.report.unknown += 1
            return None
        finally:
            terms.ask("(pop)")

    def _apply(self, case: Case, result: Result, model: dict[str, int], d: Decision) -> Case:
        other = case.copy()
        s = d.stmt
        if s is not None:
            other.reason = f"{place(s)}: {explain(d)}"
        statuses: dict[tuple[str, str, int], list[int]] = {}
        edits: dict[tuple[Any, ...], dict[int, int]] = defaultdict(dict)
        for name, value in model.items():
            source, offset = result.layer.variables[name]
            if source[0] == "answer":
                if value == 0 and source[1].startswith("FETCH-") and source[2] == "SQL":
                    other.faults[source[1:]] = "0"
                elif value == 0:
                    other.faults.pop(source[1:], None)
                if value != result.layer.variables.value(name):
                    if value:
                        other.faults[source[1:]] = str(value)
                continue
            if source[0] == "status":
                old = result.layer.variables.value
                key = source[1:]
                pair = statuses.setdefault(key, [old("|".join(map(str, (*source, k)))) for k in (0, 1)])
                pair[offset] = value
            else:
                edits[source][offset] = value
        for source, bytes_ in edits.items():
            kind = source[0]
            holder: Any
            if kind == "file":
                holder, index = other.files[source[1]].records, source[2]
            elif kind == "stdin":
                holder, index = other.stdin, source[1]
            elif kind == "arg":
                holder, index = other.args, source[1]
            else:
                holder, index = other.replies, source[1:]
                holder.setdefault(index, result.defaults[index])
            data = bytearray(holder[index])
            for offset, value in bytes_.items():
                data[offset] = value
            holder[index] = bytes(data)
        for key, (a, b) in statuses.items():
            status = chr(a) + chr(b)
            natural = "".join(chr(result.layer.variables.value("|".join(map(str, ("status", *key, k))))) for k in (0, 1))
            if status == natural:
                continue
            path, verb, n = key
            if status == "35" and verb == "OPEN" and n == 1 and path in other.files:
                other.files[path].present = False  # a missing file needs no trick
            elif status == "00":
                other.faults.pop(key, None)
                if path in other.files:
                    other.files[path].present = True
            else:
                other.faults[key] = status
                if s is not None:
                    other.reason = f"{place(s)}: the {ordinal(n)} {verb} of {path} answers {status}"
        for f in other.files.values():
            f.tidy()
        return other

    def edges(self, seconds: float) -> list[Case]:
        """Cases that put each comparison exactly at its limit."""
        deadline = time.time() + seconds
        out = []
        done: set[Any] = set()
        for case in [c for c, _ in self.report.kept] + [c for bucket in self.reached.values() for c in bucket]:
            if time.time() > deadline:
                break
            if self.tried["edges of", case.digest()]:
                continue
            self.tried["edges of", case.digest()] = 1
            result = self.again(case)
            for i, d in enumerate(result.path):
                ways = frozenset(w for sid, w in result.branches if d.stmt is not None and sid == d.stmt.id) if d.edges else frozenset()
                for name, formula in d.edges:
                    key = (d.site, name, ways)
                    if key in done or self.tried["edge", key] >= 3 or time.time() > deadline:
                        continue
                    self.tried["edge", key] += 1
                    solved = self.solve(case, result, i, formula)
                    if solved is not None:
                        done.add(key)
                        solved.reason = explain_edge(d, name)
                        out.append(solved)
        return out

    def feeding(self, names: frozenset[str]) -> dict[str, int]:
        """These names and those they are calculated from, with the distance."""
        from .align import names_in

        if not self.sources:
            for s in self.statements.values():
                a = s.a
                if s.verb == "MOVE":
                    pairs = [(a["targets"], a["value"])]
                elif s.verb in ("ADD", "SUBTRACT", "COMPUTE", "MULTIPLY", "DIVIDE"):
                    pairs = [(a.get("giving") or a["to"], [a.get("from"), a.get("value"), a.get("left"), a.get("to")])]
                else:
                    continue
                for targets, values in pairs:
                    for target in names_in(targets):
                        self.sources[target] |= set(names_in(values))
        out = dict.fromkeys(names, 0)
        for hop in (1, 2):
            for name in [n for n, k in out.items() if k == hop - 1]:
                for source in sorted(self.sources.get(name, ())):
                    out.setdefault(source, hop)
        return out

    def vary(self, case: Case, named: frozenset[str] = frozenset()) -> Iterator[Case]:
        """The same case with other numbers in the fields that hold one, those
        that a statement names before the others."""
        places: list[tuple[str, Callable[[Case], list[bytes]], int, int, int, Type]] = []
        for path, f in case.files.items():
            shape = self.shapes.get(path)
            if shape is None or not f.present:
                continue
            for n in range(min(len(f.records), 3)):
                places += [(name, lambda c, path=path: c.files[path].records, n, o, s, t) for o, s, t, name in shape.fields
                           if t.kind == NUM and not any(o < k + z and k < o + s for k, z in shape.keys)]
        first = 1 if self.cics else 0
        items = [i for i in self.linkage] if not self.cics else []
        for n, item in enumerate(items):
            places += [(name, lambda c: c.args, first + n, o, s, t) for o, s, t, name in _elementary(item, -item.offset) if t.kind == NUM]
        near = self.feeding(named) if named else {}
        places.sort(key=lambda x: near.get(x[0], 9))
        together = [x for x in places if x[0] in near]
        for digits_ in ("2857143", "61803399", "31415927") if len(together) > 1 else ():  # rounding shows when several are not round
            other = case.copy()
            for name, holder, n, offset, size, t in together:
                k = max(1, (t.digits + 1) // 2 + (t.digits > 2))
                data = V.write_number((int((digits_ * 3)[len(name) % 7 :][:k]), max(t.scale, 0)), size, t)
                if data is not None:
                    rows = holder(other)
                    rows[n] = rows[n][:offset] + data + rows[n][offset + size :]
            for f in other.files.values():
                f.tidy()
            other.reason = f"{case.reason}, other amounts" if case.reason else "other amounts"
            yield other
        for name, holder, n, offset, size, t in places:
            digits = max(1, t.digits)
            for text in ("7" * (digits - digits // 3), "9" * digits, "1" * (digits // 2 + 1)):
                for sign in (1, -1) if t.signed else (1,):
                    data = V.write_number((sign * int(text), max(t.scale, 0)), size, t)
                    if data is None:
                        continue
                    other = case.copy()
                    rows = holder(other)
                    rows[n] = rows[n][:offset] + data + rows[n][offset + size :]
                    for f in other.files.values():
                        f.tidy()
                    other.reason = f"{case.reason}, other {name}" if case.reason else f"other {name}"
                    yield other

    # -- result ------------------------------------------------------------

    def _minimise(self) -> None:
        """Keep the fewest, simplest cases with the same coverage."""
        report = self.report
        left_branches = set(report.branches)
        left_statements = set(report.statements)
        left_findings = set(report.findings)
        left_uses = set(report.uses)
        pool = list(report.kept)
        chosen = []
        while pool and (left_branches or left_statements or left_findings or left_uses):
            best = max(pool, key=lambda x: (
                len(x[1].branches & left_branches) * 2 + len(x[1].covered & left_statements) + len(set(x[1].findings) & left_findings) * 3
                + len(x[1].uses & left_uses),
                -x[0].weight()))
            gain = (best[1].branches & left_branches, best[1].covered & left_statements, set(best[1].findings) & left_findings,
                    best[1].uses & left_uses)
            if not any(gain):
                break
            chosen.append(best)
            pool.remove(best)
            left_branches -= gain[0]
            left_statements -= gain[1]
            left_findings -= gain[2]
            left_uses -= gain[3]
        chosen.sort(key=lambda x: x[0].weight())
        for n, (case, _) in enumerate(chosen, 1):
            case.name = f"case-{n:03}"
        report.kept = chosen


ENDLESS = 60  # calls of one missing program in a run


_VALUE = re.compile(r"\((v\d+) (\d+|\(- \d+\))\)")


class _Hooks:
    """Programs that are called but not provided. Known system routines are
    modelled; for any other one, what it returns is an input of the test."""

    def __init__(self, known: dict[str, Any], layer: Layer, case: Case, calls: list[Any]):
        self.known, self.layer, self.case, self.calls = known, layer, case, calls
        self.counts: dict[str, int] = defaultdict(int)

    def __contains__(self, name: str) -> bool:
        return True

    def __getitem__(self, name: str) -> Any:
        if name in self.known:
            return self.known[name]
        if QUIET.fullmatch(name):
            return lambda m, args: self._wait(name, m, args)
        if name in SYSTEM:
            return SYSTEM[name] or (lambda m, args: self._wait(name, m, args))
        return lambda m, args: self._stub(name, m, args)

    def _wait(self, name: str, m: Machine, args: list[Any]) -> None:
        self.counts[name] += 1
        given = [m.snapshot(a) if a is not None else b"" for a in args]
        self.calls.append((name, self.counts[name], given, given))

    def _stub(self, name: str, m: Machine, args: list[Any]) -> None:
        self.counts[name] += 1
        n = self.counts[name]
        if n > ENDLESS:
            raise StepLimit(name + ENDLESS_TEXT)
        before = [m.snapshot(a) if a is not None else b"" for a in args]
        after = []
        for k, a in enumerate(args):
            if a is None:
                after.append(b"")
                continue
            data = self.case.replies.get((name, n, k), before[k])[: a.size].ljust(a.size)
            m.defaults[name, n, k] = data  # type: ignore[attr-defined]
            m.put(a, data, self.layer.input_cells(("reply", name, n, k), data) if self.layer is not None else None)
            after.append(data)
        self.calls.append((name, n, before, after))


def _abend(m: Machine, args: list[Any]) -> None:
    raise Abend(m.field_number(args[0])[0] if args and args[0] is not None else 0)


# Routines of GnuCOBOL that act on the computer and leave their arguments alone.
QUIET = re.compile(r"SYSTEM|C\$(COPY|DELETE|SLEEP|MAKEDIR|CHDIR)|CBL_(COPY|DELETE|RENAME)_FILE|CBL_(CREATE|DELETE|CHANGE)_DIR|CBL_OC_NANOSLEEP")
SYSTEM = {"CEE3ABD": _abend, "ILBOABN0": _abend, "MVSWAIT": None, "ILBOWAT0": None}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

OPPOSITE = {"=": "<>", "<>": "=", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}


def operand_text(x: Any) -> str:
    return "a value" if x is None else f'"{x[1]}"' if isinstance(x, tuple) else str(x)


def place(s: Stmt | None) -> str:
    """Where a statement is; copybooks are named."""
    if s is None:
        return "line 0"
    name, _, suffix = s.file.rpartition("/")[2].rpartition(".")
    return f"{name} line {s.line}" if suffix.lower() in ("cpy", "copy", "dcl") else f"line {s.line}"


def explain_edge(d: Decision, name: str) -> str:
    kind, *rest = d.site[1:]
    where = place(d.stmt) + ": "
    if kind == "fits":
        return where + f"{rest[0]} before rounding ends in exactly half a unit"
    if kind not in ("rel", "cond"):
        return where + f"{operand_text(rest[-1])} {name}"
    left, right = (rest[1], rest[2]) if kind == "rel" else (rest[0], rest[2] if rest[2] is not None and name.endswith("high") else rest[1])
    return where + f"{operand_text(left)} {'equal to' if name.startswith('equal') else 'just ' + name.split()[0]} {operand_text(right)}"


def ordinal(n: int) -> str:
    return f"{n}{'th' if 10 < n % 100 < 14 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def explain(d: Decision) -> str:
    """What a case is after, once decision ``d`` is turned round."""
    kind, *rest = d.site[1:]
    now = not d.way

    text = operand_text
    if kind == "rel":
        op, left, right = rest
        return f"{text(left)} {op if now else OPPOSITE[op]} {text(right)}"
    if kind == "cond":
        subject, low, high = rest
        return f"{text(subject)} {'is' if now else 'is not'} {text(low)}" + (f" to {text(high)}" if high is not None else "")
    if kind == "class":
        return f"{text(rest[1])} {'is' if now else 'is not'} {rest[0].lower()}"
    if kind in ("digits", "number"):
        return f"{text(rest[0])} {'holds' if now else 'does not hold'} a number"
    if kind == "fits":
        return f"the result {'fits' if now else 'does not fit'} in {rest[0]}"
    if kind == "key":
        return f"the key {'matches' if now else 'does not match'} record {rest[1] + 1} of {rest[0]}"
    if kind == "sign":
        return f"the sign {'is' if now else 'is not'} {str(rest[0]).lower()}"
    if kind == "divisor":
        return "the divisor is zero" if not now else "the divisor is not zero"
    return " ".join(map(str, d.site[1:])) + f" {'holds' if now else 'fails'}"


def slim(result: Result) -> Result:
    """The observable part of a result."""
    from dataclasses import replace

    return replace(result, layer=None, path=[], events=[])


def _elementary(item: Item, base: int) -> list[tuple[int, int, Type, str]]:
    """Elementary fields of a group, REDEFINES left out."""
    out = []
    for k in range(item.entry.occurs or 1):
        at = base + k * item.size
        if item.type.kind == GROUP:
            for child in item.children:
                if not child.entry.redefines:
                    out += _elementary(child, at)
        else:
            out.append((at + item.offset, item.size, item.type, item.name))
    return out


def _key_offset(fields: list[tuple[int, int, Type, str]], key: Item) -> int:
    """Where the key sits in the record: the field of the same size whose
    name looks most like the key's, else the start."""
    wanted = set(key.name.split("-"))
    best = (0, 0)
    for offset, size, _, name in fields:
        if size == key.size:
            best = max(best, (len(wanted & set(name.split("-"))), -offset))
    return -best[1]


def _detail(item: Item) -> int:
    return len(_elementary(item, 0))


def _readable(raw: bytes, t: Type) -> bool:
    if t.usage == "DISPLAY":
        return V.display_digits(raw, t)[0].isdigit()
    if t.usage == "COMP-3":
        return raw.hex()[:-1].isdigit()
    return True


def plausible(t: Type, size: int, n: int, key: bool, name: str = "") -> bytes:
    if t.kind == NUM and t.scale == 0 and not key and (number := day(name, t.digits)) is not None:
        return V.write_number((number, 0), size, t) or default_bytes(t, size)
    if t.kind == NUM:
        return V.write_number((n, 0) if t.scale <= 0 or n else (n, t.scale), size, t) or default_bytes(t, size)
    if t.kind in (ALNUM, ALPHA):
        usual = sample(name, size, n)
        if usual is not None and (t.kind == ALNUM or usual.strip().isalpha()) and (not key or usual != sample(name, size, n + 1)):
            return usual
        if key:
            return b"%0*d" % (size, n % 10 ** min(size, 18)) if t.kind == ALNUM else b"A" * size
        return b"A".ljust(size)
    if t.kind == NEDIT:
        return V.write_number((n, 0), size, t) or b" " * size
    return default_bytes(t, size)
