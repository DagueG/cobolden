"""Mutation testing: how many small mistakes do the tests notice?

A mutant is the program with one plausible mistake: ``>`` for ``>=``, a
constant off by one, a statement left out. A test kills it when the result
changes. Mutants run on our machine, which agrees with GnuCOBOL on every
published case.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import chain
from typing import Any

from .ast import And, Bin, CondName, Func, IsClass, IsSign, Neg, Not, Num, Or, Ref, Rel, Stmt, Str
from .cases import Case
from .files import Dataset, Disk, settle
from .layout import Dialect
from .machine import Fault, Machine, StepLimit, temp

SWAPS = {"<": ("<=", ">"), "<=": ("<",), ">": (">=", "<"), ">=": (">",), "=": ("<>",), "<>": ("=",)}
NEUTRAL = {"+": 0, "-": 0, "*": 1, "/": 1}
ARITHMETIC = {"+": "-", "-": "+", "*": "/", "/": "*"}
LATE = "a result too long is cut too late"
SKIPPABLE = frozenset(
    ["MOVE", "ADD", "SUBTRACT", "MULTIPLY", "DIVIDE", "COMPUTE", "PERFORM", "SET", "INITIALIZE", "WRITE", "REWRITE", "DELETE", "STRING", "UNSTRING", "INSPECT", "DISPLAY", "CALL", "CLOSE", "EXEC"])


@dataclass(slots=True)
class Mutant:
    stmt: Stmt
    what: str
    apply: Callable[[], None]
    undo: Callable[[], None]
    killed_by: str = ""


@dataclass(slots=True)
class Score:
    total: int = 0
    killed: int = 0
    survivors: list[Mutant] = field(default_factory=list)
    unreached: int = 0
    possible: int = 0  # more than total when time ran out


def _swap(holder: Any, name: str, new: Any) -> tuple[Callable[[], None], Callable[[], None]]:
    old = getattr(holder, name)
    return (lambda: setattr(holder, name, new)), (lambda: setattr(holder, name, old))


def _conditions(c: Any) -> Iterator[Any]:
    yield c
    if isinstance(c, (And, Or)):
        yield from _conditions(c.left)
        yield from _conditions(c.right)
    elif isinstance(c, Not):
        yield from _conditions(c.value)


def _expressions(e: Any) -> Iterator[Any]:
    yield e
    if isinstance(e, Bin):
        yield from _expressions(e.left)
        yield from _expressions(e.right)
    elif isinstance(e, Neg):
        yield from _expressions(e.value)
    elif isinstance(e, Func):
        for a in e.args:
            yield from _expressions(a)


def _literal(s: Stmt, e: Any) -> Iterator[Mutant]:
    if isinstance(e, Num):
        new = e.value + Decimal(1).scaleb(-e.scale)
        text = f"{new:f}"
        old = (e.value, e.text)

        def apply() -> None:
            e.value, e.text = new, text

        def undo() -> None:
            e.value, e.text = old

        yield Mutant(s, f"{old[1]} becomes {text}", apply, undo)
    elif isinstance(e, Str) and e.value.strip():
        changed = ("X" if e.value[0] != "X" else "Y") + e.value[1:]
        yield Mutant(s, f"{e.value!r} becomes {changed!r}", *_swap(e, "value", changed))


def _condition_mutants(s: Stmt, c: Any, entry: Callable[[Any], None]) -> Iterator[Mutant]:
    yield Mutant(s, "condition negated", lambda: entry(Not(c)), lambda: entry(c))
    for node in _conditions(c):
        if isinstance(node, Rel):
            for op in SWAPS[node.op]:
                yield Mutant(s, f"{node.op} becomes {op}", *_swap(node, "op", op))
            for side in (node.left, node.right):
                for e in _expressions(side):
                    if isinstance(e, Num) or isinstance(e, Str):
                        yield from _literal(s, e)
        elif isinstance(node, (And, Or)):
            kind = "AND becomes OR" if isinstance(node, And) else "OR becomes AND"
            other: Any = Or(node.left, node.right) if isinstance(node, And) else And(node.left, node.right)
            if node is c:
                yield Mutant(s, kind, lambda o=other: entry(o), lambda: entry(c))
        elif isinstance(node, (IsClass, IsSign)):
            yield Mutant(s, "test negated", *_swap(node, "negated", not node.negated))
        elif isinstance(node, CondName):
            pass  # covered by the negation of the whole condition


def mutants_of(s: Stmt) -> Iterator[Mutant]:
    a = s.a

    def setter(name: str) -> Callable[[Any], None]:
        return lambda value: a.__setitem__(name, value)

    if s.verb in SKIPPABLE:
        yield Mutant(s, "left out", *_swap(s, "verb", "CONTINUE"))
    if s.verb == "IF":
        yield from _condition_mutants(s, a["cond"], setter("cond"))
    elif s.verb == "PERFORM" and a["until"] is not None:
        yield from _condition_mutants(s, a["until"], setter("until"))
    elif s.verb == "EVALUATE":
        for k, (line, tests, body) in enumerate(a["whens"]):
            if body:
                old = a["whens"][k]
                yield Mutant(s, f"WHEN of line {line} left out", lambda k=k, x=(line, [], body): a["whens"].__setitem__(k, x),
                             lambda k=k, x=old: a["whens"].__setitem__(k, x))
            for row in tests:
                for n, test in enumerate(row):
                    if test[0] == "cond":
                        put = lambda c, row=row, n=n: row.__setitem__(n, ("cond", c))
                        for m in _condition_mutants(s, test[1], put):
                            m.what = f"WHEN of line {line}: {m.what}"
                            yield m
                    elif test[0] != "any":
                        for e in test[2:]:
                            for m in _literal(s, e):
                                m.what = f"WHEN of line {line}: {m.what}"
                                yield m
    elif s.verb == "MOVE":
        yield from _literal(s, a["value"])
    elif s.verb == "COMPUTE":
        for e in _expressions(a["value"]):
            if isinstance(e, Bin) and e.op in NEUTRAL and not isinstance(e.right, Num):
                neutral = Num(Decimal(NEUTRAL[e.op]), 1, 0, str(NEUTRAL[e.op]))
                yield Mutant(s, f"what follows {e.op} left out", *_swap(e, "right", neutral))
            if isinstance(e, Bin) and e.op in ARITHMETIC:
                yield Mutant(s, f"{e.op} becomes {ARITHMETIC[e.op]}", *_swap(e, "op", ARITHMETIC[e.op]))
            elif isinstance(e, Num):
                yield from _literal(s, e)
    elif s.verb in ("ADD", "SUBTRACT") and not a["corr"]:
        for e in a["from"]:
            yield from _literal(s, e)
        if s.verb == "ADD" and a["to"] and not a["giving"] and isinstance(a["to"][0][0], Ref):
            yield Mutant(s, "ADD becomes SUBTRACT", *_swap(s, "verb", "SUBTRACT"))
        elif s.verb == "SUBTRACT" and not a["giving"]:
            yield Mutant(s, "SUBTRACT becomes ADD", *_swap(s, "verb", "ADD"))
    if s.verb in ("MULTIPLY", "DIVIDE"):
        one = Num(Decimal(1), 1, 0, "1")
        if not isinstance(a["left"], Num) and (s.verb == "MULTIPLY" or a["mode"] == "INTO"):
            what = "divisor" if s.verb == "DIVIDE" else "first factor"
            yield Mutant(s, f"{what} taken as 1", lambda: a.__setitem__("left", one), lambda x=a["left"]: a.__setitem__("left", x))
        elif s.verb == "DIVIDE" and a.get("giving") and not isinstance(a["to"][0][0], Num):
            yield Mutant(s, "divisor taken as 1", lambda x=(one, False): a["to"].__setitem__(0, x), lambda x=a["to"][0]: a["to"].__setitem__(0, x))
    if s.verb in ("ADD", "SUBTRACT", "COMPUTE", "MULTIPLY", "DIVIDE"):
        for name in ("giving",) if a.get("giving") else ("to",):
            for k, target in enumerate(a.get(name) or ()):
                if isinstance(target, tuple) and isinstance(target[0], Ref):
                    ref, rounded = target
                    changes = [("ROUNDED removed", False), ("halves rounded to even", "even")] if rounded else (
                        [] if s.verb in ("ADD", "SUBTRACT") else [("ROUNDED added", True)])
                    for what, new in changes:
                        yield Mutant(s, what, lambda k=k, n=name, x=(ref, new): a[n].__setitem__(k, x),
                                     lambda k=k, n=name, x=target: a[n].__setitem__(k, x))
    if s.verb in ("ADD", "SUBTRACT", "COMPUTE", "MULTIPLY", "DIVIDE") and a.get("on") is None and a.get("not_on") is None:
        # COBOL drops the digits that do not fit. Another language may refuse
        # the result, or keep it whole until it is written.
        yield Mutant(s, "a result too long is not stored", lambda: a.__setitem__("on", []), lambda: a.__setitem__("on", None))
        yield Mutant(s, LATE, lambda: a.__setitem__("late", True), lambda: a.pop("late"))


def fingerprint(ending: str, code: int, stdout: list[bytes], files: dict[str, Any], args: list[bytes]) -> Any:
    return (ending, code, tuple(stdout), tuple(args),
            tuple(sorted((k, tuple(r[1] if isinstance(r, tuple) else bytes(r) for r in d.records)) for k, d in files.items())))


class Bench:
    """Runs cases without the symbolic layer, which is several times faster."""

    def __init__(self, programs: list[Any], dialect: Dialect, hooks: dict[str, Any], online: Callable[[Machine], Any] | None = None):
        self.programs, self.dialect, self.hooks, self.online = programs, dialect, hooks, online or (lambda m: None)
        self.branches: set[Any] = set()
        self.uses: set[Any] = set()
        self.received: dict[Any, Any] = {}
        self.undefined = False
        self.endless = False  # stopped before its end
        self.reports: set[str] = set()  # files that are printed
        self.late = False
        self.prints = False  # count what an online program displays, which goes to a log
        from .explorer import program_statements
        from .online import is_called

        self.called = is_called(program_statements(programs[:1]))
        self.prepare: Callable[[Machine], None] = lambda m: None  # called before each run

    def outline(self, case: Case) -> set[Any]:
        """Branches taken by a case."""
        self.run(case)
        return set() if self.undefined else self.branches | self.uses

    def run(self, case: Case, max_steps: int = 200_000) -> tuple[Any, set[int], int]:
        from .explorer import Abend, _Hooks

        disk = Disk()
        m = Machine(self.programs, self.dialect, disk, max_steps=max_steps)
        m.faults, m.clock = dict(case.faults), dict(case.clock)
        for path, f in case.files.items():
            if f.present:
                records: list[Any] = list(zip(f.numbers, f.records)) if f.organization == "RELATIVE" else list(f.records)
                disk.files[path] = Dataset(f.organization, records, f.keys, f.duplicates, [], f.high, f.low)
        m.stdin = list(case.stdin)
        m.uncut = {} if self.late else None
        args = [temp(x) if x else None for x in case.args]
        m.case, m.calls, m.defaults = case, [], {}  # type: ignore[attr-defined]
        m.hooks = _Hooks(self.hooks, None, case, m.calls)  # type: ignore[assignment, arg-type, attr-defined]
        online = self.online(m)
        ending, code = "normal", 0
        self.prepare(m)
        try:
            code = m.run(self.programs[0].name, args)
        except Abend as x:
            ending, code = "abend", x.code
        except Fault as x:
            ending = "fault " + x.kind
        except StepLimit:
            ending = "loop"
        except (ArithmeticError, ValueError, LookupError, TypeError, RecursionError) as x:
            ending = "broken " + type(x).__name__
        if m._line:
            m.stdout.append(m._line)
        self.branches, self.uses, self.received = m.branches, m.uses, m.received
        self.endless = ending == "loop" and not m.undefined
        self.undefined = m.undefined or ending == "loop"  # neither makes a test
        calls = [(name, n, *before) for name, n, before, _ in m.calls]  # type: ignore[attr-defined]
        settle(disk, self.reports)
        printed = fingerprint(ending, code, m.stdout, disk.files, [a.raw() if a else b"" for a in args])
        if online is not None:  # what an online program does is what it shows
            shown = tuple((c.command, c.written, *(b for _, b in c.shown())) for c in online.log)
            result = (ending, online.ending, *([tuple(m.stdout)] if self.prints else [])) if any(c.command.startswith("CICS") for c in online.log) else printed
            if self.called and ending == "normal":
                shown += tuple(a.raw() if a else b"" for a in args[1:])
            return (result, shown, tuple(calls)), m.covered, m.steps
        return (printed, tuple(calls)), m.covered, m.steps


def score(bench: Bench, statements: list[Stmt], cases: list[Case], deadline: float = float("inf")) -> Score:
    """Run every mutant against the cases that reach its statement."""
    out = Score()
    base = []
    for case in cases:
        expected, covered, steps = bench.run(case)
        base.append((case, expected, covered, steps))
    base.sort(key=lambda x: x[3])
    every = [m for s in statements for m in mutants_of(s)]
    out.possible = len(every)
    random.Random(1).shuffle(every)  # so that a part of them is a fair sample
    for mutant in every:
        if time.time() > deadline:
            break
        out.total += 1
        reaching = [x for x in base if mutant.stmt.id in x[2]]
        if not reaching:
            out.unreached += 1
        elif kill(bench, mutant, reaching):
            out.killed += 1
        else:
            out.survivors.append(mutant)
    out.survivors.sort(key=lambda m: m.stmt.id)
    return out


def kill(bench: Bench, mutant: Mutant, reaching: list[tuple[Case, Any, set[int], int]]) -> bool:
    bench.late = mutant.what == LATE
    if bench.late:
        reaching = [(case, bench.run(case)[0], covered, steps) for case, _, covered, steps in reaching]
    mutant.apply()
    try:
        for case, expected, _, steps in reaching:
            got, _, _ = bench.run(case, steps * 3 + 2000)
            if got != expected:
                mutant.killed_by = case.name
                return True
    finally:
        mutant.undo()
        bench.late = False
    return False


def strengthen(bench: Bench, survivors: list[Mutant], pool: list[Case], deadline: float = float("inf")) -> tuple[list[Case], list[Mutant]]:
    """Cases of ``pool`` that notice mistakes the current tests miss."""
    added: list[Case] = []
    left = list(survivors)
    for case in pool:
        if not left or time.time() > deadline:
            break
        expected, covered, steps = bench.run(case)
        if bench.undefined:
            continue
        still = []
        hit = 0
        for mutant in left:
            if mutant.stmt.id in covered and kill(bench, mutant, [(case, expected, covered, steps)]):
                hit += 1
            else:
                still.append(mutant)
        if hit:
            added.append(case)
            left = still
    return added, left


DECIDES = frozenset(("IF", "EVALUATE", "PERFORM"))


def unmask(bench: Bench, survivors: list[Mutant], pool: list[Case], vary: Callable[..., Iterator[Case]],
           deadline: float) -> tuple[list[Case], list[Mutant]]:
    """Some mistakes send the program the wrong way without a visible effect:
    two rates give the same minimum fee. Other amounts tell them apart."""
    added: list[Case] = []
    left: list[Mutant] = []
    facts: dict[str, tuple[Any, set[int], int, set[Any]]] = {}

    def original(case: Case) -> tuple[Any, set[int], int, set[Any]]:
        key = case.digest()
        if key not in facts:
            expected, covered, steps = bench.run(case)
            facts[key] = (None if bench.undefined else expected, covered, steps, bench.branches)
        return facts[key]

    from .align import names_in
    from .explorer import place

    def attempts(mutant: Mutant) -> Iterator[Case]:
        at = place(mutant.stmt) + ": "
        named = frozenset(names_in(mutant.stmt.a))
        near = 0
        simple = sorted(pool, key=lambda c: (not c.reason.startswith(at), c.weight()))
        # The simplest cases may all stop short of where a wrong value shows,
        # so every other one is among those that run the most statements.
        full = sorted(pool, key=lambda c: (-len(original(c)[1]), c.weight()))
        for case in {id(c): c for both in zip(simple, full) for c in both}.values():
            expected, covered, steps, branches = original(case)
            if expected is None or mutant.stmt.id not in covered:
                continue
            if mutant.stmt.verb in DECIDES:
                mutant.apply()
                try:
                    bench.run(case, steps * 3 + 2000)
                finally:
                    mutant.undo()
                if bench.branches == branches:
                    continue
            yield from vary(case, named)
            near += 1
            if near >= 6:
                return

    for n, mutant in enumerate(survivors):
        if time.time() > deadline:
            left += survivors[n:]
            break
        for tries, case in enumerate(chain(tuple(added), attempts(mutant))):
            if tries > 150 or time.time() > deadline:
                left.append(mutant)
                break
            expected, covered, steps, _ = original(case)
            if expected is not None and mutant.stmt.id in covered and kill(bench, mutant, [(case, expected, covered, steps)]):
                if all(case is not x for x in added):
                    added.append(case)
                break
        else:
            left.append(mutant)
    return added, left
