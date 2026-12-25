"""Inputs on which two versions of a program do not do the same thing.

Tests recorded on the old version miss what a change adds: a rule for amounts
over 50,000 goes unseen when no test has such an amount. So the search here
starts from both versions, and aims at the statements that changed.
"""

from __future__ import annotations

import heapq
import re
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, fields, is_dataclass, replace
from fractions import Fraction
from itertools import chain, zip_longest
from pathlib import Path
from typing import Any

from . import terms
from . import values as V
from .align import Change, Version, apply, changes, every_program, names_in, renamed, same_lines, touched, units
from .ast import And, CondName, Fig, IsClass, IsSign, Not, Num, Or, ProcRef, Program, Ref, Rel, Stmt, Str
from .cases import Case, Result
from .cics import NAMED
from .concolic import Inputs, Layer
from .explorer import Explorer, _elementary, ways
from .layout import GNU, GROUP, IBM, NUM, Type
from .machine import Fault, Machine, NotModelled, all_statements, sub_blocks
from .mutants import Bench
from .runner import BuildError, NotRun, Outcome, compare
from .suite import (
    Project,
    _area_layout,
    case_to_json,
    differences,
    matters,
    number_text,
    online_layouts,
    outcome_to_json,
    picture,
    record_differences,
    show,
    simplify,
)

Say = Callable[[str], None]
Key = tuple[Any, ...]
LONGEST = 3000  # records put before the ones under test
PROGRAM_NAME = re.compile(r"[A-Z0-9$#@_-]+")
NOT_PROGRAMS = ("SCREEN", "RETRIEVE", "RECEIVE")  # other things that answer
PATIENCE = 50_000  # statements a run may take, and more for each record it is given


class NotComparable(ValueError):
    """The two versions cannot be given the same input."""


# --------------------------------------------------------------------------
# One version, watched
# --------------------------------------------------------------------------


def leaves(c: Any) -> Iterator[Any]:
    if isinstance(c, (And, Or)):
        yield from leaves(c.left)
        yield from leaves(c.right)
    elif isinstance(c, Not):
        yield from leaves(c.value)
    elif isinstance(c, (Rel, IsClass, IsSign, CondName)):
        yield c


def conditions(s: Stmt) -> Iterator[Any]:
    a = s.a
    if s.verb == "IF":
        yield a["cond"]
    elif s.verb == "PERFORM":
        if a["until"] is not None:
            yield a["until"]
        yield from (x[3] for x in a["varying"] or () if len(x) > 3)
    elif s.verb in ("EVALUATE", "SEARCH"):
        yield from a.get("subjects") or ()
        for _, rows, _ in a["whens"]:
            for row in rows if isinstance(rows, list) else ():
                for test in row if isinstance(row, (list, tuple)) else ():
                    if isinstance(test, tuple) and test and test[0] == "cond":
                        yield test[1]


def name_of(x: Any) -> str:
    if isinstance(x, Ref):
        return x.name + (f"({', '.join(map(name_of, x.subs))})" if x.subs else "")
    if isinstance(x, Num):
        return x.text or str(x.value)
    if type(x).__name__ == "Str":
        return f"'{x.value}'"
    if type(x).__name__ == "Fig":
        return str(x.name)
    if type(x).__name__ == "Bin":
        return f"{name_of(x.left)} {x.op} {name_of(x.right)}"
    if type(x).__name__ == "Func":
        return f"FUNCTION {x.name}"
    return "..."


def wording(c: Any) -> str:
    if isinstance(c, Rel):
        return f"{name_of(c.left)} {c.op} {name_of(c.right)}"
    if isinstance(c, CondName):
        return name_of(c.ref)
    return f"{name_of(c.value)} is {'not ' if c.negated else ''}{str(c.name).lower()}"


class Side:
    """One version of the program, and what its runs show of the change."""

    def __init__(self, project: Project, changed: set[int], seconds: float, seeds: list[Case] | None = None, explorer: Explorer | None = None):
        self.project, self.changed = project, changed
        self.ex = explorer or project.explorer(seconds=seconds, seeds=seeds)
        if explorer is None:
            self.ex.aim_at(changed)
            self.ex.explore()
        self.bench = Bench(project.programs, self.ex.dialect, self.ex.hooks, self.ex.online)
        self.bench.reports = self.ex.reports
        self.bench.prepare = self._watch
        self.bench.prints = True
        self.nodes = {id(x): (s, x) for s in self.ex.statements.values() if s.id in changed for c in conditions(s) for x in leaves(c)}
        self.seen: dict[Any, set[bool]] = defaultdict(set)  # condition -> values it took, over all the runs
        self.taken: set[tuple[int, Any]] = set()
        self.reached: set[int] = set()
        self.dead = unreachable(project)
        self.rivals: set[int] | None = None

    def _watch(self, m: Machine) -> None:
        self.values: dict[Any, set[bool]] = defaultdict(set)
        self.margins: dict[Any, Fraction] = {}
        self.machine = m
        self.cuts: set[int] = set()
        nodes, values, margins, cuts, changed = self.nodes, self.values, self.margins, self.cuts, self.changed
        test, relation, store = m.test, m.relation, m.store

        def watched_test(c: Any) -> bool:
            result = test(c)
            if id(c) in nodes:
                values[id(c)].add(result)
            return result

        def watched_relation(c: Rel) -> bool:
            key: Any = id(c)
            if key not in nodes:
                if m.stmt is None or m.stmt.id not in changed or m.stmt.verb != "EVALUATE":
                    return relation(c)
                key = m.stmt.id, id(c.right)
            result = relation(c)
            left, right = m.value(c.left), m.value(c.right)
            if m.is_numeric(left) and m.is_numeric(right):
                a, b = m.number(left), m.number(right)
                gap = Fraction(a[0]) / Fraction(10) ** a[1] - Fraction(b[0]) / Fraction(10) ** b[1]
                if key not in margins or abs(gap) < abs(margins[key]):
                    margins[key] = gap
            return result

        def watched_store(number: V.Number, target: Any, rounded: bool, keep: bool) -> bool:
            done = store(number, target, rounded, keep)
            t = target.type
            if t.kind == NUM and m.stmt is not None:
                if not done or V.compare(V.read_number(target.raw(), t), (V.rescale(number, max(t.scale, 0), rounded), max(t.scale, 0))):
                    cuts.add(m.stmt.id)
            return done

        m.test, m.relation, m.store = watched_test, watched_relation, watched_store  # type: ignore[method-assign]

    def run(self, case: Case, steps: int) -> tuple[Any, set[int], int]:
        out = self.bench.run(case, steps)
        if not self.bench.undefined:
            for k, v in self.values.items():
                self.seen[k] |= v
            self.taken |= {b for b in self.bench.branches if b[0] in self.changed}
            self.reached |= out[1] & self.changed
        return out

    def state(self) -> dict[tuple[str, str], bytes]:
        """What the last run left in working storage."""
        m = self.machine
        return {(inst.program.name, storage.name): bytes(inst.places[id(storage)][0].data)
                for inst in m.instances.values() for storage in inst.layout.storages if id(storage) in inst.places}

    def open(self) -> list[Any]:
        """Conditions of the change that were never true, or never false."""
        return [k for k in self.nodes if len(self.seen.get(k, ())) < 2]


# --------------------------------------------------------------------------
# Two versions side by side
# --------------------------------------------------------------------------


@dataclass(slots=True)
class Look:
    case: Case
    differs: bool
    news: bool  # something about the change that no earlier run showed
    inside: bool  # took other branches, which may not show
    latent: bool  # left something else in storage, which may show later
    cut: bool
    margins: dict[Any, Fraction]
    reached: bool


@dataclass(slots=True)
class Hit:
    case: Case
    cut: bool
    kind: str
    rough: bool = False  # it does not end normally
    fault: bool = False  # one version reads outside a table or a field, where compilers go their own way

    @property
    def odd(self) -> bool:
        return self.cut or self.fault

    def order(self) -> tuple[Any, ...]:
        return self.fault, self.cut, self.rough, bool(self.case.faults), self.case.weight()


class Pair:
    def __init__(self, old: Side, new: Side, twins: dict[int, int]):
        self.old, self.new, self.twins = old, new, twins  # statement of old -> the same one in new
        self.back = {n: o for o, n in twins.items()}
        self.rewritten = counterparts(old, new)
        self.probed = [{id(c): s for s in side.ex.statements.values() if s.id in {x for p in self.rewritten.items() for x in p}
                        for c in list(conditions(s))[:1]} for side in (old, new)]
        self.known: dict[str, bool] = {}
        self.hits: list[Hit] = []
        self.looks: list[Look] = []
        self.dropped = 0
        self.broken = False  # one version uses a name that only the other has
        self.refuted = 0  # differences on our machine that GnuCOBOL does not show
        self.longest = 0
        self.whole: Pair | None = None  # every change together, when this is one of several
        self.undone = False
        self.patterns: set[Any] = set()
        self.recipes: list[tuple[str, bytes, int]] = []
        self.grouped: set[Any] = set()
        self.words: set[str] | None = None  # names in the changed statements

    def look(self, case: Case, remember: bool = True) -> Look | None:
        digest = case.digest()
        if remember:
            if digest in self.known:
                return None
            self.known[digest] = False
        a, covered_a, steps = self.old.run(case, allowed(case))
        undefined = self.old.bench.undefined
        ways_a = self.old.bench.branches
        b, covered_b, _ = self.new.run(case, steps * 4 + PATIENCE)
        endless = self.new.bench.endless
        undefined |= self.new.bench.undefined and not endless
        if undefined or _impossible(a) or _impossible(b) or _outside(a):
            self.dropped += remember
            self.broken |= _impossible(b)
            return None
        ways_b = self.new.bench.branches
        reached = bool(covered_a & self.old.changed or covered_b & self.new.changed)
        margins = {**{("old", k): v for k, v in self.old.margins.items()}, **{("new", k): v for k, v in self.new.margins.items()}}
        cut = bool(self.old.cuts or self.new.cuts)
        differs = a != b
        inside = latent = False
        if differs and self.whole is not None and not _differs(self.whole, case):
            differs, self.undone = False, True  # the other changes make up for this one
        elif reached and not differs:
            mine, theirs = self.old.state(), self.new.state()
            latent = any(mine[k] != theirs[k] for k in mine.keys() & theirs.keys())
            other = set(self.twins.values())
            inside = {(self.twins[s], w) for s, w in ways_a if s in self.twins} != {x for x in ways_b if x[0] in other}
        pattern = (differs, inside, frozenset((k, frozenset(v)) for side in (self.old, self.new) for k, v in side.values.items()),
                   frozenset(x for x in ways_a if x[0] in self.old.changed), frozenset(x for x in ways_b if x[0] in self.new.changed))
        news = reached and pattern not in self.patterns
        self.patterns.add(pattern)
        out = Look(case, differs, news, inside, latent, cut, margins, reached)
        if remember:
            self.known[digest] = differs
            if reached:
                self.looks.append(out)
            if differs:
                self.hits.append(Hit(case, cut, kind_of(a, b), a[0][0] != "normal" or b[0][0] != "normal", endless or _outside(b)))
                self.longest = max(self.longest, *(len(f.records) for f in case.files.values()), 0)
        return out

    # -- looking further ---------------------------------------------------

    def hunt(self, seconds: float, enough: float) -> None:
        """Aim at the change. Once a difference is found, ``enough`` more
        seconds are spent on finding an ordinary one."""
        deadline = time.time() + seconds
        found = 0.0 if not self.hits else time.time()
        seen_then = len(self.known)
        queue: list[tuple[Any, int, Look]] = []
        order = 0
        looked = 0
        self.flipped: dict[Any, int] = defaultdict(int)
        self.stretched: set[Any] = set()
        for ex, probed in zip((self.old.ex, self.new.ex), self.probed):
            ex.probed = probed
            ex.deadline = deadline
            ex.tried.clear()

        def add(look: Look | None) -> None:
            nonlocal order
            if look is not None and look.reached:
                order += 1
                rank = 0 if look.inside or look.news else 1 if look.latent else 2
                heapq.heappush(queue, ((rank, look.cut, look.case.weight(), order), order, look))

        for case in self._sizes():
            add(self.look(case))
        for look in list(self.looks):
            add(look)
        while queue and time.time() < deadline:
            if found and (time.time() > found + enough or any(not h.odd for h in self.hits) and (
                    len(self.known) > seen_then + 200 or time.time() > found + 3)):  # counted in inputs, so that two runs agree
                break
            _, _, look = heapq.heappop(queue)
            for case in self._around(look, looked):
                if time.time() > deadline:
                    break
                add(self.look(case))
                if self.hits and not found:
                    found, seen_then = time.time(), len(self.known)
                    if not self.hits[-1].odd:
                        break
            looked += 1
        if self.hits and all(h.cut for h in self.hits):
            self._soften(time.time() + enough)

    def explore(self, until: float) -> None:
        """Time is left and nothing was found: look for more ways to reach the
        change, then aim at it again."""
        for side in (self.new, self.old):
            if not side.changed - side.reached and not side.open():
                continue
            left = until - time.time()
            if left < 2 or self.hits:
                return
            side.ex.max_steps = 200_000
            side.ex.seconds = left * 0.6
            side.ex.aim_at(side.changed - side.reached or side.changed)
            side.ex.explore()
            for case in side.ex.pool:
                if time.time() < until:
                    self.look(case)
            self.hunt(until - time.time(), min(3.0, left / 5))

    def _soften(self, deadline: float) -> None:
        """Every difference so far has a number too long for its field. More
        records with smaller numbers may do the same without that."""
        for hit in sorted(self.hits, key=Hit.order)[:3]:
            for path, f in hit.case.files.items():
                shape = self.new.ex.shapes.get(path)
                if shape is None or shape.keys or not f.records:
                    continue
                for o, s, t, _ in shape.fields:
                    if t.kind != NUM or time.time() > deadline:
                        continue
                    for part in (2, 3, 5, 10, 30, 100):
                        records = []
                        for r in f.records:
                            now = _value(r[o : o + s], t)
                            data = V.write_number((now // part, max(t.scale, 0)), s, t) if now and now > part else None
                            records.append(r if data is None else r[:o] + data + r[o + s :])
                        for times in (1, 1.25, 1.5, 2, 2.5, 3, 4, 6, 10, 20, 40):
                            count = round(len(records) * times)
                            if records == f.records or count > LONGEST:
                                break
                            case = hit.case.copy()
                            case.files[path].records = (records * 41)[:count]
                            case.reason = hit.case.reason
                            look = self.look(case)
                            if look is not None and look.differs:
                                if not look.cut:
                                    return
                                break

    def _around(self, look: Look, turn: int) -> Iterator[Case]:
        if turn < 25 and not look.latent and not look.inside:
            yield from self._unshared(look)
        if turn < 8 and not look.latent:
            yield from self._groups(look.case)
        if look.latent and turn < 60:
            yield from self._again(look)
        yield from self._part(look)
        yield from self._stretch(look)
        if turn < 60 and sum(len(f.records) for f in look.case.files.values()) < 12:
            for path, record, n in self.recipes[:6]:  # what passed a limit once does it again before other inputs
                if path in look.case.files and look.case.files[path].present:
                    yield self._longer(look.case, path, record, n)
        yield from self._flip(look)
        if turn < 40 or look.inside:
            yield from self._texts(look.case)
            yield from self.new.ex.vary(look.case)

    def _unshared(self, look: Look) -> Iterator[Case]:
        """What a changed statement sets, others set as well: a flag that four
        tests raise. Turn those tests one after the other, the change staying."""
        for side in (self.old, self.new):
            if side.rivals is None:
                side.rivals = rivals(side)
            if not side.rivals:
                continue
            case, turned = look.case, set[Any]()
            for _ in range(12):
                side.ex.max_steps = allowed(case)
                result = side.ex.run(case)
                at = next((i for i, d in enumerate(result.path) if d.stmt is not None and d.stmt.id in side.rivals and d.kind == "branch"
                           and (d.stmt.id, d.site) not in turned and (d.stmt.id, True) in result.branches), None)
                if at is None or time.time() > side.ex.deadline:
                    break
                d = result.path[at]
                turned.add((d.stmt.id, d.site))
                solved = side.ex.solve(case, result, at, relax=True)
                got = self.look(solved, False) if solved is not None else None
                if got is not None and got.reached:
                    case = got.case
                    yield case
                    if got.differs:
                        return

    def _again(self, look: Look) -> Iterator[Case]:
        """Something wrong stays in storage: a total that is not reset, a flag.
        The same records once more, and in another order, give it a chance to
        be used."""
        yield from self._relatives(look.case)
        yield from self._groups(look.case)
        for path, f in look.case.files.items():
            if not f.present or f.keys or not 0 < len(f.records) <= 40 or f.organization == "RELATIVE":
                continue
            others = list(dict.fromkeys(r for x in self.looks[:40] for r in (x.case.files[path].records if path in x.case.files else ())[:3]))
            kinds = list(dict.fromkeys(f.records))
            for records in (f.records * 2, f.records * 3, f.records + f.records[::-1], f.records + [r for r in others if r not in kinds][:4],
                            *([*f.records, r, *f.records] for r in others if r not in kinds or len(kinds) > 1)):
                case = look.case.copy()
                case.files[path].records = list(records)
                case.reason = f"the records of {path} again"
                yield case

    def _sizes(self) -> Iterator[Case]:
        """A limit that moved a little shows only with some numbers of records:
        try every one up to 30."""
        done: set[str] = set()
        for look in sorted(self.looks, key=lambda x: (-len(x.case.files), x.case.weight()))[:40] if not self.new.ex.cics else ():
            for path, f in look.case.files.items():
                if path in done or not f.present or not f.records or len(f.records) > 6 or f.organization == "RELATIVE":
                    continue
                done.add(path)
                for n in range(1, 31 - len(f.records)):
                    case = self._longer(look.case, path, f.records[0], n)
                    case.reason = f"{n} more records in {path}"
                    yield case

    def _groups(self, case: Case) -> Iterator[Case]:
        """Totals, headings and pages change when a field is no longer the one
        of the record before. For each field: two groups, then three, of one
        record and of two, alike in everything else."""
        for path, f in case.files.items() if not self.new.ex.cics else ():  # a screen shows one record at a time
            shape = self.new.ex.shapes.get(path)
            if shape is None or not f.present or not f.records or len(f.records) > 12 or f.organization == "RELATIVE":
                continue
            for record in list(dict.fromkeys(f.records))[-2:]:
                rows = [x for x in shape.fields if x[1] <= 30 and not any(x[0] < k + z and k < x[0] + x[1] for k, z in f.keys)]
                for o, s, t, name in rows[:16]:
                    values = [record[o : o + s]]
                    for _ in range(2):
                        values.append(_another(values[-1], t))
                    if len(set(values)) < 3 or (path, name, record) in self.grouped:
                        continue
                    self.grouped.add((path, name, record))
                    a, b, c = (record[:o] + v + record[o + s :] for v in sorted(values))
                    for records in ([a, b], [a, a, b, b], [a, b, b, c]):
                        other = case.copy()
                        if f.keys:
                            for n in range(1, len(records)):
                                key, size = f.keys[0]
                                again = Explorer._next_key(shape, records[n - 1], 0)
                                records[n] = records[n][:key] + again[key : key + size] + records[n][key + size :]
                        other.files[path].records = records
                        other.files[path].tidy()
                        other.reason = f"groups of {name} in {path}"
                        yield other

    def _relatives(self, case: Case) -> Iterator[Case]:
        """More customers: a record that names a key of another file is copied
        with two more keys, and so is the record it names. Totals by account
        and everything else done when a key changes need that."""
        for path, f in case.files.items():
            if not f.present or not f.records or len(f.records) > 40 or f.organization == "RELATIVE":
                continue
            for other, g in case.files.items():
                if other == path or not g.present or not g.keys or not g.records:
                    continue
                shape = self.new.ex.shapes.get(other)
                offset, size = g.keys[0]
                named = next(((r, q, at) for r in dict.fromkeys(f.records) for q in g.records
                              if q[offset : offset + size].strip() and (at := r.find(q[offset : offset + size])) >= 0), None)
                if named is None or shape is None:
                    continue
                r, q, at = named
                family, targets = [r], [q]
                for _ in range(2):
                    targets.append(Explorer._next_key(shape, targets[-1], 0))
                    family.append(r[:at] + targets[-1][offset : offset + size] + r[at + size :])
                a, b, c = family
                runs = [([a] * n + [b] * 6, 1) for n in (6, 13, 16, 19)] if not f.keys else []  # breaks at other places
                # The last ones: a record that names nothing, then one that does.
                for records, known in (([a, b, c], 1), ([a, a, b, b, c, c], 1), ([a, b, a, b, a], 1), ([b, a], 3), ([a, b, a, c], 3), *runs):
                    larger = case.copy()
                    larger.files[other].records += targets[known:]
                    larger.files[path].records += records
                    if not f.keys:
                        larger.files[path].records = list(records)
                    for x in (path, other):
                        larger.files[x].tidy()
                    larger.reason = f"more records of {other} named by {path}"
                    yield larger
                # One further: the record named is there, and names one that is not.
                for third, h in case.files.items():
                    far = self.new.ex.shapes.get(third)
                    if third in (path, other) or far is None or not h.present or not h.keys or not h.records:
                        continue
                    start, length = h.keys[0]
                    record = next((x for x in h.records if x[start : start + length].strip() and x[start : start + length] in q), None)
                    if record is None:
                        continue
                    lost = Explorer._next_key(far, max(h.records, key=lambda x: x[start : start + length]), 0)[start : start + length]
                    broken = targets[1].replace(record[start : start + length], lost)
                    if broken[offset : offset + size] == targets[1][offset : offset + size]:
                        for records in ([b, a], [a, b, a]):
                            larger = case.copy()
                            larger.files[other].records.append(broken)
                            larger.files[path].records = list(records) if not f.keys else [*f.records, *records]
                            for x in (path, other):
                                larger.files[x].tidy()
                            larger.reason = f"{other} names a record of {third} that is not there"
                            yield larger

    def _texts(self, case: Case) -> Iterator[Case]:
        """Text the change works on, with a space inside, in lower case, and as
        long as the field allows: what formulas on bytes seldom come up with."""
        if self.words is None:
            self.words = {n for side in (self.old, self.new) for i in side.changed for n in names_in(side.ex.statements[i].a)}
        screens = {key: online_layouts(self.new.ex).get("SCREEN", []) for key in case.replies if key[0] == "SCREEN"}
        places: list[tuple[str, Any, int, int]] = [("reply", key, o, s) for key, rows in screens.items() for o, s, name, numeric in rows
                                                   if name in self.words and s > 3 and not numeric]
        for path, f in case.files.items():
            shape = self.new.ex.shapes.get(path)
            if shape is not None and f.present:
                places += [("file", (path, n), o, s) for n in range(min(2, len(f.records))) for o, s, t, name in shape.fields
                           if name in self.words and s > 3 and t.kind != NUM]
        for kind, where, o, s in places[:12]:
            for text in (b"MARY ANN", b"mary", b" MARY", b"M" * s):
                other = case.copy()
                data = other.replies[where] if kind == "reply" else other.files[where[0]].records[where[1]]
                data = data[:o] + text[:s].ljust(s) + data[o + s :]
                if kind == "reply":
                    other.replies[where] = data
                else:
                    other.files[where[0]].records[where[1]] = data
                    other.files[where[0]].tidy()
                other.reason = "other texts"
                yield other

    def _part(self, look: Look) -> Iterator[Case]:
        """Run both versions on one input, with formulas, and ask for an input
        on which a later decision goes two ways, or an output differs."""
        if sum(len(f.records) for f in look.case.files.values()) > 60:
            return
        old, new = self.old.ex, self.new.ex
        old.max_steps = new.max_steps = allowed(look.case)
        a, b = old.run(look.case), new.run(look.case)
        targets: list[tuple[Any, int, int, Any]] = []  # what, steps of old, steps of new, formula
        i = last = 0
        together = True
        # A condition that was rewritten: when is it no longer the same?
        mine: dict[int, list[Any]] = defaultdict(list)
        for x in a.layer.probes:
            mine[x[0]].append(x)
        count: dict[int, int] = defaultdict(int)
        for s, j, formula, way in b.layer.probes:
            twin_id = self.rewritten.get(s, -1)
            if count[s] < len(mine[twin_id]):
                _, k, other, was = mine[twin_id][count[s]]
                if way == was and terms.digest(formula) != terms.digest(other):
                    targets.append((("condition", s, way), k, j, terms.Or(terms.And(other, terms.Not(formula)), terms.And(formula, terms.Not(other)))))
            count[s] += 1
        for j, d in enumerate(b.path):
            if d.stmt is None or d.stmt.id not in self.back:
                continue
            home = self.back[d.stmt.id]
            twin = ((home, d.site[0][1]) if isinstance(d.site[0], tuple) else home, *d.site[1:])
            k = next((k for k in range(i, min(i + 40, len(a.path))) if a.path[k].site == twin), None)
            if k is None:
                continue
            i, last, e = k + 1, j + 1, a.path[k]
            if e.way != d.way:
                together = False
                break
            if d.kind != "pin" and terms.digest(e.formula) != terms.digest(d.formula):
                targets.append((d.site, k, j, terms.Or(terms.And(e.formula, terms.Not(d.formula)), terms.And(d.formula, terms.Not(e.formula)))))
        if together:
            end = len(a.path), len(b.path)
            targets += [(what, *end, formula) for what, formula in _outputs(a, b)]
        if look.inside:  # they went different ways: turn what comes next, to let it show
            for ex, result, start in ((new, b, last), (old, a, i)):
                for n in range(start, min(len(result.path), start + 30)):
                    d = result.path[n]
                    if d.kind != "pin" and self.flipped["after", d.site, d.way] < 4 and time.time() < new.deadline:
                        self.flipped["after", d.site, d.way] += 1
                        solved = ex.solve(look.case, result, n, relax=True)
                        if solved is not None:
                            yield solved
        path = b.path or a.path
        if not targets or not path:
            return
        both = replace(b, layer=_Both(a.layer, b.layer), defaults=_longest(a.defaults, b.defaults, len))
        done = 0
        terms.patience(300)  # many of these have no answer, and are hard to refuse
        found: list[Case] = []
        for what, k, j, formula in targets:
            if self.flipped["part", what] >= 5 or done >= 40 or time.time() > new.deadline:
                continue
            self.flipped["part", what] += 1
            done += 1
            steps = [*a.path[:k], *b.path[:j]]
            for constraints in ([d.formula for d in steps], [d.formula for d in steps if d.kind == "branch"]):
                model = new._check(both.layer, formula, constraints, False)
                if model is not None:
                    solved = new._apply(look.case, both, model, path[min(j, len(path) - 1)])
                    solved.reason = "the two versions part"
                    found.append(solved)
                    break
        terms.patience(1500)
        yield from found

    def _flip(self, look: Look) -> Iterator[Case]:
        """Turn the decisions taken in the changed statements, whatever they are."""
        for side in (self.new, self.old):
            if sum(len(f.records) for f in look.case.files.values()) > 400:
                continue
            side.ex.max_steps = allowed(look.case)
            result = side.ex.run(look.case)
            steps = [i for i, d in enumerate(result.path) if d.kind != "pin" and d.stmt is not None and d.stmt.id in side.changed]
            by_site: dict[Any, list[int]] = defaultdict(list)
            for i in steps:
                by_site[result.path[i].site, result.path[i].way].append(i)
            for key, at in by_site.items():
                for i in dict.fromkeys((at[-1], at[0])):
                    if self.flipped[key] >= 12 or time.time() > side.ex.deadline:
                        break
                    self.flipped[key] += 1
                    solved = side.ex.solve(look.case, result, i, relax=True)
                    if solved is not None:
                        yield solved
                    for name, formula in result.path[i].edges:
                        if self.flipped[key, name] < 3:
                            self.flipped[key, name] += 1
                            solved = side.ex.solve(look.case, result, i, formula)
                            if solved is not None:
                                yield solved

    def goals(self) -> set[Any]:
        """Numeric conditions of the change still to be turned."""
        return {("old", k) for k in self.old.open()} | {("new", k) for k in self.new.open()} | {
            (tag, k) for tag, side in (("old", self.old), ("new", self.new)) for look in self.looks[:50] for t, k in look.margins
            if t == tag and isinstance(k, tuple) for s, w in [(k[0], None)] if len({x for x in side.taken if x[0] == s}) < len(ways(side.ex.statements[s]))}

    def _stretch(self, look: Look) -> Iterator[Case]:
        """Counters and totals depend on all the records read so far. Put one
        more record in front, then two: how much nearer is the limit? From
        there, how many records it takes to pass it."""
        goals = {k for k in self.goals() if k in look.margins}
        if not goals:
            return
        for path, record in self._donors(look.case):
            mark = (path, record, tuple(sorted(goals, key=str)))
            if mark in self.stretched:
                continue
            self.stretched.add(mark)
            twice = []
            for n in (1, 2):
                case = self._longer(look.case, path, record, n)
                got = self.look(case, False)
                twice.append(got.margins if got is not None else {})
                yield case
            for k in goals:
                n, here = 2, twice[1].get(k)
                step = here - twice[0][k] if here is not None and k in twice[0] else 0
                for _ in range(4):
                    if here is None or not step or (here > 0) == (step > 0) and here:
                        break
                    more = -here / step
                    n += max(1, more.numerator // more.denominator)
                    if n > LONGEST:
                        break
                    case = self._longer(look.case, path, record, n)
                    got = self.look(case, False)
                    yield case
                    yield self._longer(look.case, path, record, n + 1)
                    if k not in self.goals():
                        self.recipes.append((path, record, n))
                        break
                    here = got.margins.get(k) if got is not None else None
                if k not in self.goals():
                    break

    def _donors(self, case: Case) -> Iterator[tuple[str, bytes]]:
        """Records to repeat: those of other runs, then others with large numbers."""
        found: dict[tuple[str, bytes], None] = {}
        # Those that never reach the change matter too: a counter of refusals.
        for source in chain((case,), *zip_longest((x.case for x in self.looks), self.new.ex.pool)):
            for path, f in (source.files if source is not None else {}).items():
                if f.present and path in case.files and case.files[path].present and f.organization != "RELATIVE":
                    for r in f.records[:3]:
                        found.setdefault((path, r))
            if len(found) > 60:
                break
        for path, r in list(found)[:12]:
            shape = self.new.ex.shapes.get(path)
            if shape is None:
                continue
            for o, s, t, _ in shape.fields:
                if t.kind == NUM and not any(o < k + z and k < o + s for k, z in shape.keys):
                    data = V.write_number((int("9" * max(1, t.digits)), max(t.scale, 0)), s, t)
                    if data is not None:
                        found.setdefault((path, r[:o] + data + r[o + s :]))
        yield from list(found)[:100]

    def _longer(self, case: Case, path: str, record: bytes, n: int) -> Case:
        other = case.copy()
        f = other.files[path]
        if not f.keys:
            f.records[0:0] = [record] * n
        else:
            shape = self.new.ex.shapes.get(path) or self.old.ex.shapes[path]
            last = f.records[-1] if f.records else record
            offset, size = f.keys[0]
            for _ in range(n):
                key = Explorer._next_key(shape, last, 0)[offset : offset + size]
                last = record[:offset] + key + record[offset + size :]
                f.records.append(last)
            f.tidy()
        other.reason = f"{n} more records in {path}"
        return other


class _Both:
    """What the solver needs to know about two runs on the same input."""

    def __init__(self, a: Layer, b: Layer):
        self.definitions = list({x.digest(): x for x in (*a.definitions, *b.definitions)}.values())
        self.shapes = {**a.shapes, **b.shapes}
        self.typed_names = a.typed_names | b.typed_names
        self.variables = Inputs()
        self.variables.areas = _longest(a.variables.areas, b.variables.areas, lambda x: len(x[2]))
        self.variables.single = {**a.variables.single, **b.variables.single}
        self.script = terms.Script()


def _longest(a: dict[Any, Any], b: dict[Any, Any], size: Callable[[Any], int]) -> dict[Any, Any]:
    """Both together. A field that changed size keeps the larger one."""
    return {**a, **{k: v if k not in a or size(v) >= size(a[k]) else a[k] for k, v in b.items()}}


def _outputs(a: Result, b: Result) -> Iterator[tuple[Any, Any]]:
    """Formulas true when a field written by both runs differs."""
    rows: list[tuple[Any, bytes, bytes]] = []
    for path, x in a.files.items():
        y = b.files.get(path)
        if y is not None and len(x.records) == len(y.records):
            for n, (r, s) in enumerate(zip(x.records, y.records)):
                rows.append(((path, min(n, 3)), *(z[1] if isinstance(z, tuple) else z for z in (r, s))))
    for n, (c, d) in enumerate(zip(a.execs, b.execs)):
        if c.command != d.command:
            break
        rows += [((c.command, k), r, s) for k, ((_, r), (_, s)) in enumerate(zip(c.shown(), d.shown()))]
    if len(a.layer.printed) == len(b.layer.printed):
        rows += [(("print", min(n, 30)), r, s) for n, (r, s) in enumerate(zip(a.layer.printed, b.layer.printed))]
    if len(a.calls) == len(b.calls):
        rows += [((c[0], k), r, s) for c, d in zip(a.calls, b.calls) if c[0] == d[0] for k, (r, s) in enumerate(zip(c[2], d[2]))]
    rows += [(("argument", n), r, s) for n, (r, s) in enumerate(zip(a.args, b.args))]
    for what, r, s in rows:
        mine, theirs = getattr(r, "cells", None) or {}, getattr(s, "cells", None) or {}
        if not mine and not theirs or len(r) != len(s):
            continue
        run: list[Any] = []
        start = 0
        for k in range(len(r) + 1):
            p, q = mine.get(k), theirs.get(k)
            unlike = None
            if p is not None or q is not None:
                if type(p) is type(q) is tuple and p[1] == q[1] and (p[0].type, p[0].size) == (q[0].type, q[0].size):
                    unlike = None if terms.digest(p[0].expr) == terms.digest(q[0].expr) else p[0].expr != q[0].expr
                else:
                    f, g = (z[k] if c is None else layer.byte_formula(c) for z, c, layer in ((r, p, a.layer), (s, q, b.layer)))
                    unlike = None if f is None or g is None or terms.digest(f) == terms.digest(g) else f != g
            if unlike is not None and not isinstance(unlike, bool):
                if not run:
                    start = k
                if not any(unlike is x for x in run):
                    run.append(unlike)
            elif run:
                yield (what, start), terms.Or(*run)
                run = []


def _another(value: bytes, t: Type) -> bytes:
    """The next value of a field."""
    if t.kind == NUM and V.valid(value, t):
        number = V.read_number(value, t)
        data = V.write_number((number[0] + 1, number[1]), len(value), t)
        return data if data is not None else value
    k = max(0, len(value.rstrip(b" ")) - 1)
    code = value[k]
    return value[:k] + bytes([code + 1 if 48 <= code < 57 or 65 <= code < 90 or 97 <= code < 122 else 65]) + value[k + 1 :]


def counterparts(old: Side, new: Side) -> dict[int, int]:
    """Conditions of the new version, and those of the old one they replace."""
    mine, theirs = ([s for s in sorted(side.ex.statements.values(), key=lambda s: s.id) if s.id in side.changed and s.verb in ("IF", "PERFORM")
                     and any(True for _ in conditions(s))] for side in (old, new))
    names = {s.id: set(names_in(next(iter(conditions(s))))) for s in (*mine, *theirs)}
    out: dict[int, int] = {}
    for s in theirs:
        left = [x for x in mine if x.id not in out.values() and x.verb == s.verb and names[x.id] & names[s.id]]
        if left:
            out[s.id] = max(left, key=lambda x: len(names[x.id] & names[s.id]) / len(names[x.id] | names[s.id])).id
    return out


def rivals(side: Side) -> set[int]:
    """Tests that guard a statement setting the same thing as a changed one."""

    def sets(s: Stmt) -> set[str]:
        a = s.a
        if s.verb == "SET":
            return {n for _, targets, _ in a["actions"] for n in names_in(targets)}
        if s.verb == "MOVE":
            return set(names_in(a["targets"]))
        return set(names_in(a.get("to"))) | set(names_in(a.get("giving"))) if s.verb in ("ADD", "SUBTRACT", "COMPUTE") else set()

    every = side.ex.statements.values()
    wanted = set().union(*(sets(s) for s in every if s.id in side.changed))
    return {s.id for s in every if s.verb == "IF" and s.id not in side.changed and any(
        x.id not in side.changed and not wanted.isdisjoint(sets(x)) for x in [*(s.a["then"] or ()), *(s.a["else"] or ())])} if wanted else set()


def allowed(case: Case) -> int:
    return PATIENCE + 2000 * sum(len(f.records) for f in case.files.values())


def differing(pair: Pair, case: Case) -> tuple[Any, Any] | None:
    """Both results when they are not the same, without keeping track."""
    a, _, steps = pair.old.bench.run(case, allowed(case))
    if pair.old.bench.undefined:
        return None
    b, _, _ = pair.new.bench.run(case, steps * 4 + PATIENCE)
    return (a, b) if a != b and (pair.new.bench.endless or not pair.new.bench.undefined) else None


def _impossible(result: Any) -> bool:
    """A run that says more about the versions than about the program: a name
    that only the other one defines, or a statement we could not carry out."""
    ending = str(result[0][0])
    return ending.startswith(("broken", "fault name"))


def _outside(result: Any) -> bool:
    """Uses a part of a field or an entry of a table that does not exist."""
    return str(result[0][0]).startswith(("fault refmod", "fault subscript"))


def kind_of(a: Any, b: Any) -> str:
    """Where two results differ, the most telling place first."""
    (x, *rest_a), (y, *rest_b) = a, b
    if x[0] != y[0]:
        return "ending"
    if len(x) > 4:
        if x[4] != y[4]:
            mine, theirs = dict(x[4]), dict(y[4])
            return "file " + next((k for k in sorted({*mine, *theirs}) if mine.get(k) != theirs.get(k)), "")
        if x[3] != y[3]:
            return "arguments"
        if x[1] != y[1]:
            return "code"
    if rest_a != rest_b:
        return "calls"
    return "output"


# --------------------------------------------------------------------------
# The whole comparison
# --------------------------------------------------------------------------


def check_layouts(old: Explorer, new: Explorer) -> None:
    for path, a in old.shapes.items():
        b = new.shapes.get(path)
        if b is None:
            continue
        if (a.low, a.high) != (b.low, b.high) and not a.is_input and not b.is_input and a.entry.organization == b.entry.organization and not a.keys:
            continue  # a report or an extract: what it holds can still be compared
        if (a.low, a.high) != (b.low, b.high):
            raise NotComparable(f"records of {path} go from {a.high} to {b.high} bytes, so the two versions cannot read the same file")
        if a.keys[:1] != b.keys[:1] or a.entry.organization != b.entry.organization:
            raise NotComparable(f"{path} has another key or organization, so the two versions cannot read the same file")
    if old.cics != new.cics:
        raise NotComparable("only one of the versions is an online program")
    a_sizes, b_sizes = [x.size for x in old.linkage], [x.size for x in new.linkage]
    if a_sizes != b_sizes:
        raise NotComparable(f"parameters go from {a_sizes} to {b_sizes} bytes, so the two versions cannot be called the same way")


def twins(old: Version, new: Version, every: list[Change], a: Explorer, b: Explorer) -> dict[int, int]:
    """Statements that are the same on both sides."""
    lines = {name: same_lines(path, new.files[name], old.project.fmt) for name, path in old.files.items() if name in new.files}
    out_of_date = {(c.name, n) for c in every for n in range(c.old[0], c.old[1] + 1)}
    there: dict[Any, list[int]] = defaultdict(list)
    for s in sorted(b.statements.values(), key=lambda s: s.id):
        there[new.stem(s.file), s.line, s.verb].append(s.id)
    out: dict[int, int] = {}
    count: dict[Any, int] = defaultdict(int)
    for s in sorted(a.statements.values(), key=lambda s: s.id):
        name = old.stem(s.file)
        line = lines.get(name, {}).get(s.line)
        if line is None or (name, s.line) in out_of_date:
            continue
        key = name, line, s.verb
        rows = there.get(key, [])
        if count[key] < len(rows):
            out[s.id] = rows[count[key]]
        count[key] += 1
    return out


@dataclass(slots=True)
class Finding:
    changes: list[int]  # indexes in Diff.changes; several when they only differ together
    alone: bool  # shown with these changes applied to the old version, not the whole new one
    case: Case
    texts: list[str]  # what differs, before and after
    given: list[Any]
    cut: bool
    confirmed: bool
    unchecked: str
    others: int  # more inputs with a difference
    before: dict[str, Any]
    after: dict[str, Any]


@dataclass(slots=True)
class Unit:
    changes: list[int]
    finding: Finding | None = None
    open: list[str] = field(default_factory=list)  # what was never seen
    tried: int = 0  # inputs that ran the change
    dead: bool = False  # touches no statement
    nowhere: bool = False  # only statements that nothing leads to
    undone: bool = False  # would change the result alone, but the other changes make up for it


@dataclass(slots=True)
class Diff:
    program: str
    main: str  # name of its source
    changes: list[Change]
    units: list[Unit] = field(default_factory=list)
    extra: list[Finding] = field(default_factory=list)  # changes that only differ together
    inputs: int = 0
    dropped: int = 0
    refuted: int = 0  # differences that GnuCOBOL did not show
    longest: int = 0
    renamed: dict[str, str] = field(default_factory=dict)  # nothing else changed
    called: bool = False  # it has parameters
    seconds: float = 0.0

    @property
    def findings(self) -> list[Finding]:
        return [*(u.finding for u in self.units if u.finding is not None), *self.extra]

    @property
    def status(self) -> str:
        if not self.changes:
            return "same"
        if self.findings:
            return "differs"
        return "unsettled" if any(u.open for u in self.units) else "none"


class Constants:
    """Conditions on fields that no statement of the program can change, such
    as a switch that is only set by its VALUE."""

    def __init__(self, project: Project):
        self.programs = {id(p): p for p in every_program(project.programs)}
        self.machine = Machine(project.programs, IBM if project.dialect == "ibm" else GNU)
        self.fixed: dict[int, bool] = {}  # item -> it keeps its first value
        self.named: set[str] = set()  # every name used outside a condition
        self.alone = len(self.programs) == 1 and not project.programs[0].sql
        if not self.alone:
            return
        program = project.programs[0]
        inst = self.machine.instance(program)
        self.machine.inst = inst
        self.machine._initialise(inst)
        self.layout = inst.layout

        def walk(x: Any) -> None:
            if isinstance(x, Ref):
                self.named.add(x.name)
                walk(x.subs)
            elif isinstance(x, (Rel, And, Or, Not, CondName, IsClass, IsSign, Stmt)):
                return
            elif isinstance(x, dict):
                walk(list(x.values()))
            elif isinstance(x, (list, tuple)):
                for y in x:
                    walk(y)
            elif is_dataclass(x) and not isinstance(x, type):
                walk([getattr(x, f.name) for f in fields(x) if f.name != "item"])

        for q in program.paragraphs:
            for sentence in q.sentences:
                for s in all_statements(sentence.body):
                    walk(s.a)

    def _constant(self, item: Any) -> bool:
        if item is None or item.record.file or item.record.storage.section != "WORKING-STORAGE" or len(item.record.storage.records) > 1:
            return False
        if {e.name for e in item.entry.children if e.level == 88} & self.named:
            return False  # SET ... TO TRUE
        while item is not None:
            if item.name in self.named or item.entry.redefines or item.entry.external or item.entry.occurs or any(x.entry.redefines for x in item.children):
                return False
            item = item.parent
        return True

    def test(self, c: Any) -> bool | None:
        """What it always gives, or None."""
        if not self.alone:
            return None
        if isinstance(c, (And, Or)):
            a, b = self.test(c.left), self.test(c.right)
            strong = isinstance(c, Or)
            return strong if strong in (a, b) else None if None in (a, b) else not strong
        if isinstance(c, Not):
            got = self.test(c.value)
            return None if got is None else not got
        refs = [c.ref] if isinstance(c, CondName) else [c.left, c.right] if isinstance(c, Rel) else []
        if not refs or not all(isinstance(x, (Ref, Str, Num, Fig)) for x in refs):
            return None
        refs = [x for x in refs if isinstance(x, Ref)]
        if any(x.subs or x.refmod for x in refs):
            return None
        try:
            items = [self.machine.condition_entry(x)[1].item if isinstance(c, CondName) else self.layout.find(x) for x in refs]
            return bool(self.machine.test(c)) if items and all(self._constant(x) for x in items) else None
        except (Fault, NotModelled):
            return None


def unreachable(project: Project) -> set[int]:
    """Statements that no path from the start of the program leads to, going
    by its jumps alone. Where a jump is not known, everything is reachable."""
    out: set[int] = set()

    constants = Constants(project)

    def ends(s: Stmt) -> bool:
        return s.verb in ("GOBACK", "GO") and s.a.get("depending") is None or s.verb == "STOP" or (
            s.verb == "EXEC" and s.a["kind"] == "CICS" and s.a["command"] in ("RETURN", "ABEND"))

    def walk(body: list[Stmt], over: bool, alive: list[Stmt]) -> bool:
        for s in body:
            if over:
                out.update(x.id for x in all_statements([s]))
            else:
                alive.append(s)
            fixed = constants.test(s.a["cond"]) if s.verb == "IF" else None
            for inner in sub_blocks(s):
                never = fixed is not None and inner is s.a["else" if fixed else "then"]
                walk(inner, over or never, alive)
            over = over or ends(s)
        return over

    def refs(x: Any) -> list[ProcRef]:
        if isinstance(x, ProcRef):
            return [x]
        if isinstance(x, dict):
            x = list(x.values())
        return [r for y in x for r in refs(y)] if isinstance(x, (list, tuple)) else []

    for p in every_program(project.programs):
        alive: list[list[Stmt]] = []
        passes = []  # does its end lead to the next paragraph?
        for q in p.paragraphs:
            here: list[Stmt] = []
            over = False
            for sentence in q.sentences:
                over = walk(sentence.body, over, here)
            alive.append(here)
            passes.append(not over)
        if any(s.verb in ("ALTER", "ENTRY") for body in alive for s in body):
            continue

        def spans(ref: ProcRef, p: Program = p) -> list[tuple[int, int]]:
            found = [(k, k) for k, q in enumerate(p.paragraphs) if q.name == ref.name and ref.section in ("", q.section)]
            return found + [(x.first, x.last) for x in p.sections if x.name == ref.name]

        flowing: set[int] = set()  # reached, and what follows it too
        performed: set[int] = set()
        pending = [(0, None), *((x.first, None) for x in p.sections if x.declarative)]
        while pending:
            at, last = pending.pop()  # last: where a PERFORM comes back, None for a jump
            while at < len(alive) and (last is None or at <= last) and at not in flowing:
                known = at in performed
                (flowing if last is None else performed).add(at)
                if not known:
                    for s in alive[at]:
                        if s.verb == "PERFORM" and s.a["target"] is not None:
                            ends_at = spans(s.a["thru"]) if s.a["thru"] is not None else []
                            for first, own in spans(s.a["target"]):
                                pending.append((first, max([own, *(e for _, e in ends_at)])))
                        else:
                            pending += [(first, None) for r in refs(s.a) for first, _ in spans(r)]
                if not passes[at]:
                    break
                at += 1
        for k, q in enumerate(p.paragraphs):
            if k not in flowing and k not in performed:
                out.update(x.id for sentence in q.sentences for x in all_statements(sentence.body))
    return out


def ways_open(side: Side, other: Side) -> list[str]:
    out = []
    elsewhere = {(s.line, wording(x)): other.seen.get(k, set()) for k, (s, x) in other.nodes.items()}
    texts = {text for _, text in elsewhere}
    main = side.project.source.resolve()
    dead = side.dead

    def line(s: Stmt) -> str:
        return f"line {s.line}" + ("" if Path(s.file).resolve() == main or not Path(s.file).name else f" of {Path(s.file).name}")

    for k, (s, x) in side.nodes.items():
        text = wording(x)
        if text in texts or s.id in dead:
            continue  # in both versions, or nowhere
        got = side.seen.get(k, set())
        for value in (True, False):
            if value not in got:
                out.append(f"{line(s)}: {text} was never {str(value).lower()}" if got else f"{line(s)}: {text} was never tested")
                if not got:
                    break
    for s in side.ex.statements.values():
        if s.id in side.changed and s.id not in side.reached and s.verb not in ("EXIT", "CONTINUE", "ENTRY") and s.id not in dead:
            out.append(f"{line(s)}: {s.verb} was never run")
        elif s.id in side.changed and s.verb == "EVALUATE":
            missing = [w for w in ways(s) if (s.id, w) not in side.taken]
            out += [f"line {s.a['whens'][w][0]}{line(s)[len(f'line {s.line}'):]}: this WHEN was never chosen" for w in missing if isinstance(w, int) and not isinstance(w, bool)]
    return out


def diff(old: Project, new: Project, work: Path, seconds: float = 60, say: Say = lambda text: None) -> Diff:
    started = time.time()
    a = Version.of(old)
    b = Version.of(new, a.main)
    every = changes(a, b)
    out = Diff(new.programs[0].name, a.main, every)
    if every and (names := renamed(a, b)):
        out.renamed, out.changes, every = names, [], []
    if not every:
        return out
    check_layouts(old.explorer(seconds=0), new.explorer(seconds=0))
    old_lines = {(c.name, n) for c in every for n in c.old_lines}
    new_lines = {(c.name, n) for c in every for n in c.new_lines}
    new_lines |= {(b.stem(t.file), t.line) for p in new.programs for t in p.tokens if b.stem(t.file) not in a.files}  # new copybooks

    share = seconds * 0.22
    one = Side(old, touched(a, old_lines), share)
    say(f"old version explored in {time.time() - started:.0f} s")
    seeds = [c for c, _ in one.ex.report.kept]
    two = Side(new, touched(b, new_lines), share, seeds)
    say(f"new version explored in {time.time() - started:.0f} s")
    for version, side in (("old", one), ("new", two)):
        lost = next((r.detail for _, r in side.ex.report.kept if r.ending == "fault" and r.detail.startswith("name: ")), "")
        if lost:
            raise NotComparable(f"the {version} version cannot be run: {lost.removeprefix('name: ')}")
    pool: dict[str, Case] = {}
    for side in (one, two):
        for c in [*(c for c, _ in side.ex.report.kept), *side.ex.edges(seconds * 0.05), *side.ex.pool]:
            pool.setdefault(c.digest(), c)
    whole = Pair(one, two, twins(a, b, every, one.ex, two.ex))
    limit = time.time() + seconds * 0.2
    for c in sorted(pool.values(), key=lambda c: c.weight()):
        whole.look(c)
        if time.time() > limit:
            break
    say(f"{len(whole.known)} inputs run on both, {len(whole.hits)} differ")

    picked = units(a, b, every)
    pairs: list[tuple[list[int], Pair]] = []
    if len(picked) == 1:
        pairs.append((picked[0], whole))
    else:
        for n, group in enumerate(picked):
            try:
                pairs.append((group, _partial(a, b, every, group, work / f"part{n}", whole)))
            except Exception as x:  # it does not stand alone
                say(f"change {n + 1} cannot be applied alone: {x}")
    left = max(seconds * 0.2, seconds * 0.85 - (time.time() - started))
    standing: list[Pair] = []
    for n, (group, pair) in enumerate(pairs):
        unit = Unit(group)
        out.units.append(unit)
        if not pair.old.changed and not pair.new.changed and not pair.hits:
            unit.dead = True
            standing.append(pair)
            continue
        if not pair.hits and pair.old.changed <= pair.old.dead and pair.new.changed <= pair.new.dead:
            unit.nowhere = True
            standing.append(pair)
            continue
        until = time.time() + left / (len(pairs) - n)
        pair.hunt(until - time.time(), min(6.0, seconds / 10))
        if not pair.hits and until - time.time() > 2:
            pair.explore(until)
        left = max(seconds * 0.1, seconds * 0.85 - (time.time() - started))
        unit.tried = len(pair.looks)
        if pair is not whole and not pair.hits and (not unit.tried or pair.broken):  # it cannot run without the others
            out.units.pop()
            continue
        say(f"change {n + 1}: {len(pair.hits)} of {len(pair.looks)} inputs that run it differ")
        if pair.hits:
            try:
                unit.finding = conclude(pair, group, pair is not whole, work / f"unit{n}", 12)
            except BuildError:
                if pair is whole:
                    raise
                out.units.pop()  # these changes only make sense with others
                continue
        standing.append(pair)
        if unit.finding is None:
            unit.undone = pair.undone
            unit.open = [] if pair.undone else list(dict.fromkeys(ways_open(pair.new, pair.old) + ways_open(pair.old, pair.new)))
    if len(standing) < len(picked):
        until = time.time() + max(left, seconds * 0.1) / 2
        for case in sorted((x.case for _, p in pairs if p is not whole for x in p.looks if x.news), key=Case.weight):
            whole.look(case)  # what was found for a part serves for the rest
            if time.time() > until:
                break
        whole.hunt(left, min(6.0, seconds / 10))
    if whole not in standing and whole.hits:
        together = [h for h in sorted(whole.hits, key=Hit.order)[:200] if not any(_differs(p, h.case) for p in standing)]
        if together:
            whole.hits = together
            found = conclude(whole, sorted({n for g in picked for n in g}), False, work / "whole", 12)
            if found is not None:
                out.extra.append(found)
    said = {n for u in out.units for n in u.changes} | {n for f in out.extra for n in f.changes}
    if rest := [n for n in range(len(every)) if n not in said]:
        out.units.append(Unit(rest, open=list(dict.fromkeys(ways_open(whole.new, whole.old) + ways_open(whole.old, whole.new))), tried=len(whole.looks)))
    everyone = [whole, *(p for _, p in pairs if p is not whole)]
    out.inputs = len(set().union(*(p.known for p in everyone)))
    out.dropped = max(p.dropped for p in everyone)
    out.refuted = sum(p.refuted for p in everyone)
    out.longest = max((len(f.records) for p in everyone for x in p.looks for f in x.case.files.values()), default=0)
    out.called = bool(new.programs[0].using) and not two.ex.cics
    out.seconds = time.time() - started
    return out


def _differs(pair: Pair, case: Case) -> bool:
    look = pair.look(case, False)
    return look is not None and look.differs


def _partial(a: Version, b: Version, every: list[Change], group: list[int], folder: Path, whole: Pair) -> Pair:
    """The old version against itself with one change."""
    project = apply(a, b, [every[n] for n in group], folder)
    version = Version.of(project, a.main)
    mine = [every[n] for n in group]
    again = changes(a, version)
    new_lines = {(c.name, n) for c in again for n in c.new_lines}
    ex = project.explorer(seconds=0)
    check_layouts(whole.old.ex, ex)
    old_side = Side(whole.old.project, touched(a, {(c.name, n) for c in mine for n in c.old_lines}), 0, explorer=whole.old.ex)
    ex.hints = {**whole.old.ex.hints, **whole.new.ex.hints}
    new_side = Side(project, touched(version, new_lines), 0, explorer=ex)
    pair = Pair(old_side, new_side, twins(a, version, again, whole.old.ex, ex))
    pair.whole = whole
    unlocked = time.time() + 6
    for look in [*whole.looks]:
        pair.look(look.case)
        if time.time() > unlocked:
            break
    return pair


# --------------------------------------------------------------------------
# From an input to an explanation
# --------------------------------------------------------------------------


def conclude(pair: Pair, group: list[int], alone: bool, work: Path, seconds: float) -> Finding | None:
    """The simplest input that shows the difference, checked in GnuCOBOL."""
    deadline = time.time() + seconds
    pair.hits.sort(key=Hit.order)
    judge: Judge | None = None
    try:
        judge = Judge(pair, work)
    except BuildError as x:
        if alone:
            raise
        said = next((line for line in str(x).splitlines() if "error" in line), "")
        reason = str(x)[0].upper() + str(x)[1:] if isinstance(x, NotRun) else f"GnuCOBOL does not accept the program: {said.rpartition('error: ')[2] or str(x)[:100]}"
    first: Finding | None = None
    others = pair.hits[6:]
    for hit in [*pair.hits[:6], *others[:: max(1, len(others) // 6)]]:  # the simplest ones, then some of all kinds
        if first is not None and time.time() > deadline:
            break
        case = shorten(pair, hit, deadline)
        look = pair.look(case, False)
        cut = look.cut if look is not None else hit.cut
        case.name, case.reason = "example", hit.case.reason
        texts, before, after, verdict = judge(case) if judge is not None else (ours(pair, case), {}, {}, reason)
        if verdict == SAME:
            pair.refuted += 1
            continue
        if verdict and first is None:
            first = Finding(group, alone, case, texts, given(pair, case, deadline + 4), cut, False, verdict, len(pair.hits) - 1, before, after)
        if not verdict:
            return Finding(group, alone, case, texts, given(pair, case, deadline + 4), cut, True, "", len(pair.hits) - 1, before, after)
    return first


def layouts(ex: Explorer) -> dict[str, Any]:
    return {**{name: [[o, s, n or "FILLER", picture(t)] for o, s, t, n in shape.fields] for name, shape in sorted(ex.shapes.items())}, **online_layouts(ex)}


def resized(pair: Pair) -> dict[str, Any]:
    """Output files whose records changed length, with the fields of both."""
    old, new = pair.old.ex.shapes, pair.new.ex.shapes
    return {name: [[[o, s, n or "FILLER", picture(t)] for o, s, t, n in x.fields] for x in (old[name], new[name])]
            for name in old.keys() & new.keys() if (old[name].low, old[name].high) != (new[name].low, new[name].high)}


class Judge:
    """Both versions under GnuCOBOL."""

    def __init__(self, pair: Pair, work: Path):
        self.pair = pair
        self.runners = []
        for tag, side in (("old", pair.old), ("new", pair.new)):
            stubs = {name for look in pair.looks[:50] for name, *_ in look.case.replies if PROGRAM_NAME.fullmatch(name) and name not in NOT_PROGRAMS}
            stubs |= set(side.project.unknown)
            runner = side.project.runner(work / tag, side.ex.shapes, stubs)
            runner.build()
            self.runners.append(runner)

    def __call__(self, case: Case) -> tuple[list[str], dict[str, Any], dict[str, Any], str]:
        """What differs, both outcomes, and why it is not certain, if so."""
        after = self.pair.new.ex.run(case)
        if after.ending == "loop":
            return ["ending: before the program ends, after it is still running when we stop it"], {}, {}, "Not run in GnuCOBOL, where it would not end."
        outcomes: list[Outcome] = []
        results = []
        wrong = []
        for side, runner in zip((self.pair.old, self.pair.new), self.runners):
            ours = side.ex.run(case)
            theirs = runner.run(case, execs=ours.execs, calls=ours.calls)
            results.append(ours)
            outcomes.append(theirs)
            wrong += [f"GnuCOBOL does not give the same result as our machine: {x}" for x in compare(ours, theirs, case.files)]
        calls = results[0].execs
        suite = {"layouts": layouts(self.pair.new.ex), "resized": resized(self.pair), "files": {x: ["REPORT"] for x in self.pair.new.ex.reports}}
        a, b = outcomes
        texts = differences(a, b, suite, calls, self.pair.old.project, ("before", "after"))
        if len(results[0].execs) != len(results[1].execs) or [c.command for c in results[0].execs] != [c.command for c in results[1].execs]:
            texts = [t for t in texts if "EXEC" not in t]
        if calls:
            texts = exec_changes(calls, results[1].execs, self.pair.old.project, self.pair.new.project) + [t for t in texts if "EXEC" not in t and not (self.pair.new.ex.cics and t.startswith("return code"))]
        if texts and all(" statement: before " in t for t in texts):
            wrong = ["The database is not simulated: what the new statement does there is for you to judge"]
        if calls and not texts:
            texts = ["the EXEC statements that ask for data are not the same"]
        passed = [[(n, k, *map(bytes, x)) for n, k, x, _ in r.calls] for r in results]
        if passed[0] != passed[1] and not calls:
            from .report import readable

            k = next((i for i, (x, y) in enumerate(zip(*passed)) if x != y), min(map(len, passed)))
            x, y = (", ".join(readable(z) for z in p[k][2:]) if k < len(p) else "no call" for p in passed)
            name = next(p[k][0] for p in passed if k < len(p))
            if any(o.passed != {(m, i, j): bytes(z) for m, i, before, _ in r.calls for j, z in enumerate(before)} for r, o in zip(results, outcomes)):
                wrong.append("GnuCOBOL passes something else to the other program")
            texts.append(f"call {k + 1}, to {name}: before {x}, after {y}")
        if results[1].ending == "fault" and results[1].detail.startswith(("refmod", "subscript")):
            stmt = results[1].layer.m.stmt
            place = f"line {stmt.line}" if stmt is not None else "reference"
            texts = [f"{place}: before a valid reference, after {results[1].detail.partition(': ')[2]}"]
            wrong = ["What happens then depends on the compiler and its options"]
        if a == b and not calls and all(x.ending in ("normal", "abend") for x in outcomes):
            return [], {}, {}, SAME  # whatever our machine says
        verdict = "" if texts and not wrong else wrong[0][0].upper() + wrong[0][1:] + "." if wrong else "GnuCOBOL shows no difference"
        return texts, outcome_to_json(a), outcome_to_json(b), verdict


SAME = "GnuCOBOL gives the same result."
INWARD = ("ASSIGN", "ASKTIME", "FORMATTIME", "RECEIVE", "HANDLE", "IGNORE", "READ", "STARTBR", "ENDBR", "RESETBR", "UNLOCK", "SELECT", "FETCH",
          "OPEN", "CLOSE", "INQUIRE", "ADDRESS", "GETMAIN", "FREEMAIN", "SYNCPOINT", "GU", "GN", "GHU", "GHN", "SCHD", "PCB", "TERM", "BIF")


def ours(pair: Pair, case: Case) -> list[str]:
    """What differs on our machine alone."""
    outcomes = []
    for side in (pair.old, pair.new):
        r = side.ex.run(case)
        outcomes.append(Outcome(r.ending, r.code, r.stdout, {k: [bytes(x[1] if isinstance(x, tuple) else x) for x in d.records] for k, d in r.files.items()},
                                [bytes(x) for x in r.args], seen=[b"".join(c.before) for c in r.execs]))
    return differences(*outcomes, {"layouts": layouts(pair.new.ex), "resized": resized(pair), "files": {x: ["REPORT"] for x in pair.new.ex.reports}}, side.ex.run(case).execs, pair.old.project, ("before", "after"))


def exec_changes(a: list[Any], b: list[Any], old: Project, new: Project) -> list[str]:
    """What the terminal, the files and the other programs see change."""
    for x, y in zip(a, b):  # a database answers what the test says, whatever is asked: the question itself must not change
        if x.command == y.command and x.written != y.written and not x.command.startswith("CICS"):
            return [f"{x.command} statement: before {p}, after {q}" for p, q in [_part_that_changed(x.written, y.written)]]
        if x.command != y.command:
            break
    mine, theirs = ([c for c in calls if not c.command.split()[1].startswith(INWARD)] for calls in (a, b))
    out: list[str] = []
    for n in range(max(len(mine), len(theirs))):
        x, y = (z[n] if n < len(z) else None for z in (mine, theirs))
        if x is not None and y is not None and x.command == y.command:
            if x.written != y.written:
                out.append(f"{x.command} options: before {x.written or 'none'}, after {y.written or 'none'}")
            for (name, p), (_, q) in zip(x.shown(), y.shown()):
                if p != q:
                    out += record_differences(f"{x.command}, {name}", _area_layout(new, y, name), [bytes(p)], [bytes(q)], 6, ("before", "after"))
        else:
            out.append(f"before {told(x, old)}, after {told(y, new)}")
        if out:
            break
    return out


def _part_that_changed(a: str, b: str) -> tuple[str, str]:
    """The words that differ, with a few around them."""
    x, y = a.split(), b.split()
    first = next((k for k, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
    last = next((k for k, (p, q) in enumerate(zip(x[::-1], y[::-1])) if p != q), 0)
    last = min(last, min(len(x), len(y)) - first)

    def part(words: list[str]) -> str:
        end = len(words) - last
        return ("... " if first > 6 else "") + " ".join(words[max(0, first - 6) if first > 6 else 0 : end + 4]) + (" ..." if last > 4 else "")

    return part(x), part(y)


def told(c: Any, project: Project) -> str:
    """An EXEC statement in a few words: where it goes, or what it shows."""
    if c is None:
        return "nothing more"
    parts = [c.command, *filter(None, [c.said])]
    for name, area in zip(c.names, c.before):
        if name in NAMED and area.strip(b"\0 "):
            parts.append(show(bytes(area).rstrip()))
        elif name in ("FROM", "TEXT"):
            for o, s, label, _ in _area_layout(project, c, name):
                if ("MSG" in label or "MESSAGE" in label) and s > 8 and area[o : o + s].strip(b"\0 "):
                    parts.append(show(bytes(area[o : o + s]).strip(b"\0 ")))
    return " ".join(parts)


def shorten(pair: Pair, hit: Hit, deadline: float) -> Case:
    """The same difference with fewer records and ordinary values."""

    def holds(case: Case) -> bool:
        got = differing(pair, case)
        return got is not None and kind_of(*got) == hit.kind and (hit.cut or not (pair.old.cuts or pair.new.cuts))

    best = hit.case.copy()
    for path in hit.case.files:
        size = len(best.files[path].records) // 2
        while size:
            at = 0
            while at < len(best.files[path].records) and time.time() < deadline:
                other = best.copy()
                del other.files[path].records[at : at + size]
                other.files[path].tidy()
                if holds(other):
                    best = other
                else:
                    at += size
            size //= 2
    return simplify(pair.new.ex, best, holds, deadline)


def _value(data: bytes, t: Type) -> int | None:
    return V.read_number(data, t)[0] if V.valid(data, t) else None


def _text(n: int, size: int, t: Type) -> str:
    data = V.write_number((n, max(t.scale, 0)), size, t)
    return (number_text(data, picture(t)) if data is not None else None) or str(n)


def _shown(data: bytes, t: Type) -> str:
    if not data.strip(b" "):
        return "spaces"
    return (number_text(data, picture(t)) if t.kind == NUM else None) or show(data.rstrip())


def _echoes(value: bytes, results: Any) -> bool:
    """A number that is only passed on says nothing about the difference."""
    return results is not None and value in repr(results[0]).encode("latin-1") and value in repr(results[1]).encode("latin-1")


def given(pair: Pair, case: Case, deadline: float) -> list[Any]:
    """The input, reduced to the fields the difference depends on.

    [where, [[field, value, range or ""]]] for each record. The range is what
    the field can be, the rest of the input staying as it is.
    """

    def differs(other: Case) -> bool:
        return differing(pair, other) is not None

    def limit(value: int, end: int, build: Callable[[int], Case | None]) -> int:
        """The last value towards ``end`` that still shows the difference."""
        other = build(end)
        if other is None:
            return value
        if differs(other):
            return end
        good, bad = value, end
        while abs(good - bad) > 1:
            middle = (good + bad) // 2
            other = build(middle)
            if other is not None and differs(other):
                good = middle
            else:
                bad = middle
        return good

    def fields_of(rows: list[tuple[int, int, Type, str]], data: bytes, keys: Any, put: Callable[[bytes], Case]) -> list[Any]:
        out = []
        for o, s, t, name in rows:
            now = data[o : o + s]
            if len(now) < s or not name:
                continue
            is_key = any(o < k + z and k < o + s for k, z in keys)
            if t.kind == NUM and (value := _value(now, t)) is not None and not is_key and time.time() < deadline:
                def build(n: int, o: int = o, s: int = s, t: Type = t) -> Case | None:
                    new = V.write_number((n, max(t.scale, 0)), s, t)
                    return put(data[:o] + new + data[o + s :]) if new is not None else None

                top = 10 ** max(1, t.digits) - 1
                bottom = -top if t.signed else 0
                low, high = limit(value, bottom, build), limit(value, top, build)
                if (low, high) != (bottom, top):
                    a, b = _text(low, s, t), _text(high, s, t)
                    text = f"only {a}" if low == high else f"{a} or more" if high == top else f"{b} or less" if low == bottom else f"{a} to {b}"
                    out.append([name, _text(value, s, t), text])
            elif t.kind == NUM and not is_key and _value(now, t) is None and time.time() < deadline:
                zero = V.write_number((0, max(t.scale, 0)), s, t)
                if zero is not None and not differs(put(data[:o] + zero + data[o + s :])):
                    out.append([name, show(now), "not a number"])
            elif is_key:
                text = _shown(now, t)
                out.append([name, text[1:-1] if text.startswith("'") else text, "key"])
            elif t.kind != NUM and time.time() < deadline:
                blank = b"Z" * s if now.strip() != b"Z" * s else b"Y" * s
                if not differs(put(data[:o] + blank + data[o + s :])):
                    out.append([name, show(now.rstrip() or b" "), ""])
        return out

    base = differing(pair, case)
    told_apart = set(matters(pair.new.ex, pair.new.ex.run(case)))

    def amounts(rows: list[tuple[int, int, Type, str]], data: bytes, put: Callable[[bytes], Case], told: list[Any]) -> list[Any]:
        """Numbers that any value could replace, but that count in the result
        shown: without them the limits of the others make no sense."""
        out = []
        for o, s, t, name in rows:
            now = data[o : o + s]
            if t.kind != NUM or not name or any(name == x[0] for x in told) or not _value(now, t) or len(out) >= 4 or time.time() > deadline:
                continue
            zero = V.write_number((0, max(t.scale, 0)), s, t)
            if zero is not None and differing(pair, put(data[:o] + zero + data[o + s :])) != base and _echoes(now, base) is False:
                out.append([name, _text(_value(now, t) or 0, s, t), ""])
        return out

    out: list[Any] = []
    for path, f in case.files.items():
        shape = pair.new.ex.shapes.get(path) or pair.old.ex.shapes.get(path)
        if not f.present:
            out.append([f"{path} does not exist", []])
            continue
        if shape is None or not f.records:
            continue
        n = 0
        while n < len(f.records):
            last = n
            while last + 1 < len(f.records) and f.records[last + 1] == f.records[n]:
                last += 1

            def put(data: bytes, n: int = n, last: int = last, path: str = path) -> Case:
                other = case.copy()
                other.files[path].records[n : last + 1] = [data] * (last + 1 - n)
                other.files[path].tidy()
                return other

            rows = fields_of(shape.fields, f.records[n], shape.keys, put)
            rows += amounts([x for x in shape.fields if not any(x[0] < k + z and k < x[0] + x[1] for k, z in shape.keys)], f.records[n], put, rows)
            if n and len(f.records[n]) == len(f.records[n - 1]):  # a group that ends: what counts is that the field is not the same
                here, before = f.records[n], f.records[n - 1]
                for o, s, t, name in shape.fields:
                    if (name and here[o : o + s] != before[o : o + s] and all(name != x[0] for x in rows) and time.time() < deadline
                            and not differs(put(here[:o] + before[o : o + s] + here[o + s :]))):
                        rows.append([name, _shown(here[o : o + s], t), f"not {_shown(before[o : o + s], t)}, as in record {n}"])
            rows += [[name, _shown(f.records[n][o : o + s], t), ""] for o, s, t, name in shape.fields  # codes the program looks at
                     if name and t.kind != NUM and s <= 10 and f"{path}[{n + 1}].{name}" in told_apart and all(name != x[0] for x in rows)][:4]
            if not rows and last > n:  # they count together, not field by field
                rows = [[name, _shown(f.records[n][o : o + s], t), ""] for o, s, t, name in shape.fields if name and f.records[n][o : o + s].strip(b" \0")][:3]
            out.append([f"{path} record {n + 1}" if n == last else f"{path} records {n + 1} to {last + 1}, all the same", rows])
            n = last + 1
            if len(out) > 80:
                out.append([f"{path}: {len(f.records) - n} more records", []])
                break
    ex = pair.new.ex
    if not ex.cics:
        for k, item in enumerate(ex.linkage):
            if k < len(case.args) and case.args[k]:
                def put_arg(data: bytes, k: int = k) -> Case:
                    other = case.copy()
                    other.args[k] = data
                    return other

                rows = fields_of(_elementary(item, -item.offset), case.args[k], (), put_arg)
                out.append([f"Parameter {item.name}", rows + amounts(_elementary(item, -item.offset), case.args[k], put_arg, rows)])
    for n, line in enumerate(case.stdin):
        out.append([f"Input line {n + 1}: {show(line.rstrip())}", []])
    for (path, verb, n), status in sorted(case.faults.items()) if not ex.cics else ():
        out.append([f"SQL {path.replace('-', ' ')} {n} answers {status}" if verb == "SQL" else f"SQL {path.replace('-', ' ')} {n} gives SQLERRD(3) = {status}" if verb == "SQLERRD" else
                    f"{verb} {n} of {path} answers {status}", []])
    if ex.cics:
        from .report import describe

        row = {**case_to_json(case), "expected": {"ending": "", "code": 0, "stdout": []}, "matters": matters(ex, ex.run(case))}
        shown = describe(row, {"layouts": layouts(ex), "aid": ex.aid, "areas": {}})["given"]
        files = (*(f"{p} record" for p in case.files), *(f"{name} call " for name, *_ in case.replies if name != "SCREEN"))
        out += [[where, [[a, b, ""] for a, b, important in rows if important]] for where, rows in shown if not where.startswith(files)]
    fields = pair.new.bench.received if pair.new.bench.run(case, allowed(case)) else {}
    for key, data in sorted(case.replies.items()):
        name, n, k = key
        if name == "SCREEN":
            continue

        def put_reply(new: bytes, key: Any = key) -> Case:
            other = case.copy()
            other.replies[key] = new
            return other

        place = f"{name} {n} gives" if name.startswith(("SQL", "DLI", "FETCH", "GET", "READQ")) else f"{name}, call {n}, gives"
        f = fields.get(key)
        if f is None or f.item is None:
            out.append([f"{place} {show(data)}", []])
            continue
        places = [(o, s, t, x or f.item.name) for o, s, t, x in _elementary(f.item, -f.item.offset)] if f.type.kind == GROUP else [(0, f.size, f.type, f.item.name)]
        rows = fields_of(places, data, (), put_reply)
        rows += amounts(places, data, put_reply, rows)
        if not rows and not differs(put_reply(b"\0" * len(data))):
            rows = [[x, _shown(data[o : o + s], t), ""] for o, s, t, x in places if data[o : o + s].strip(b" \0")][:3]
        if rows:
            out.append([place, rows])
    return [x for x in out if x[1] or not x[0].startswith("Parameter ") and (not x[0].endswith("record 1") or len(out) < 6)]
