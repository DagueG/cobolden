"""The symbolic layer: follows input bytes through a concrete run.

The machine runs normally on real values. Next to storage, a *shadow* records
for each byte which input it comes from, either directly (a byte variable) or
through arithmetic (one byte of a number whose value is a formula). Every
decision that depends on an input is added to the path as a Z3 condition. The
explorer then asks Z3 for inputs that take a decision the other way.

Where exact tracking is not worth it the layer falls back on the concrete
value. That can only make the explorer miss a case, never invent one: a new
input counts for what it does when it is run, not for what was predicted.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from math import gcd
from typing import Any

from . import terms as z3
from . import values as V
from .ast import And, Fig, IsClass, Not, Num, Or, Rel, Stmt, Str
from .functions import is_number
from .layout import AEDIT, ALNUM, ALPHA, FLOAT, GROUP, NEDIT, NUM, TEXT, Type
from .machine import Block, Field, Machine

INT = z3.IntVal
MAX_ORDER = 40  # bytes compared symbolically by < and >


LENGTHS = 6  # digits typed for NUMVAL, at most


class Sym(tuple):
    """A machine number that also knows its formula: value = num / den."""

    num: Any
    den: int

    def __new__(cls, pair: V.Number, num: Any, den: int = 1) -> Sym:
        self = super().__new__(cls, pair)
        self.num, self.den = num, den
        return self


class Traced(bytes):
    """Bytes with the shadow cells they were copied with."""

    cells: dict[int, Any]


def traced(data: bytes, cells: dict[int, Any]) -> bytes:
    if not cells:
        return bytes(data)
    out = Traced(data)
    out.cells = cells
    return out


def fraction(n: V.Number) -> tuple[Any, int]:
    if isinstance(n, Sym):
        return n.num, n.den
    value, scale = n
    return (value, V.pow10(scale)) if scale >= 0 else (value * V.pow10(-scale), 1)


def reduced(num: Any, den: int) -> tuple[Any, int]:
    if isinstance(num, int):
        g = gcd(num, den) or 1
        return num // g, den // g
    return num, den


# --------------------------------------------------------------------------
# Shadow cells
# --------------------------------------------------------------------------


@dataclass(slots=True, eq=False)
class NumCell:
    """A number written in storage. Byte k of it is ``(cell, k)``."""

    type: Type
    size: int
    expr: Any  # integer count of 10**-scale
    negative: bool  # sign in the concrete run
    digits: list[Any] | None = None


@dataclass(slots=True)
class Decision:
    """One step of the path that depends on inputs."""

    formula: Any  # true in this run
    site: tuple[Any, ...]  # what was decided, stable from run to run
    way: Any
    stmt: Stmt | None
    kind: str  # branch, assume, pin
    edges: tuple[tuple[str, Any], ...] = ()  # values at the limit of a comparison


@dataclass(slots=True)
class Event:
    """Something about the shape of the input: end of file, key not found."""

    kind: str
    stmt: Stmt | None
    data: dict[str, Any] = field(default_factory=dict)


class Ops:
    """Arithmetic on numbers that may carry a formula."""

    def __init__(self, layer: Layer):
        self.layer = layer

    def add(self, a: V.Number, b: V.Number) -> V.Number:
        return self._linear(V.add(a, b), a, b, 1)

    def sub(self, a: V.Number, b: V.Number) -> V.Number:
        return self._linear(V.sub(a, b), a, b, -1)

    @staticmethod
    def _linear(result: V.Number, a: V.Number, b: V.Number, sign: int) -> V.Number:
        if not isinstance(a, Sym) and not isinstance(b, Sym):
            return result
        (x, dx), (y, dy) = fraction(a), fraction(b)
        den = dx * dy // gcd(dx, dy)
        return Sym(result, x * (den // dx) + y * (sign * (den // dy)), den)

    def mul(self, a: V.Number, b: V.Number) -> V.Number:
        result = V.mul(a, b)
        if not isinstance(a, Sym) and not isinstance(b, Sym):
            return result
        (x, dx), (y, dy) = fraction(a), fraction(b)
        return Sym(result, x * y, dx * dy)

    def div(self, a: V.Number, b: V.Number) -> V.Number:
        if isinstance(b, Sym):
            self.layer.decide(b.num != 0, ("divisor",), b[0] != 0, "branch")
        result = V.div(a, b)
        if isinstance(b, Sym):
            b = self.layer.pinned(b)
        if not isinstance(a, Sym):
            return result
        x, dx = fraction(a)
        y, dy = reduced(*fraction(b))
        if y < 0:
            x, y = -x, -y
        return Sym(result, x * dy, dx * y)

    def power(self, a: V.Number, b: V.Number) -> V.Number:
        if isinstance(b, Sym):
            b = self.layer.pinned(b)
        result = V.power(a, b)
        n = V.normalize(b)
        if isinstance(a, Sym) and n[1] <= 0 and 1 <= n[0] <= 3 and n[1] == 0:
            num, den = a.num, a.den
            out, d = num, den
            for _ in range(n[0] - 1):
                out, d = out * num, d * den
            return Sym(result, out, d)
        return result


# --------------------------------------------------------------------------
# The layer
# --------------------------------------------------------------------------


class Inputs:
    """Where each variable of a run comes from, and its value there."""

    def __init__(self) -> None:
        self.areas: dict[str, tuple[tuple[Any, ...], int, bytes]] = {}
        self.single: dict[str, tuple[tuple[Any, ...], int]] = {}

    def _area(self, name: str) -> tuple[tuple[Any, ...], int, int] | None:
        prefix, _, at = name.rpartition("|")
        area = self.areas.get(prefix)
        if area is None:
            return None
        source, start, data = area
        k = int(at)
        return (source, k, data[k - start]) if start <= k < start + len(data) else None

    def get(self, name: str, default: Any = None) -> Any:
        if name in self.single:
            return self.single[name][0], 0
        got = self._area(name)
        return default if got is None else got[:2]

    def __contains__(self, name: str) -> bool:
        return name in self.single or self._area(name) is not None

    def __getitem__(self, name: str) -> tuple[tuple[Any, ...], int]:
        got = self.get(name)
        if got is None:
            raise KeyError(name)
        return got

    def value(self, name: str) -> int:
        if name in self.single:
            return self.single[name][1]
        got = self._area(name)
        if got is None:
            raise KeyError(name)
        return got[2]


_CELLS: dict[str, list[Any]] = {}  # source -> its variables, the same in every run


class Layer:
    def __init__(self, machine: Machine):
        self.m = machine
        machine.symbolic = self
        machine.ops = Ops(self)
        self.path: list[Decision] = []
        self.events: list[Event] = []
        self.definitions: list[Any] = []  # facts about auxiliary variables
        self.typed_names: set[str] = set()
        self.shapes: dict[str, Any] = {}  # variable -> what its bytes must look like
        self.hints: dict[tuple[Any, ...], Type] = {}  # (source, offset, size) read as this type
        self.findings: dict[tuple[str, int, str], str] = {}
        self.printed: list[bytes] = []  # operands of DISPLAY
        self.probes: list[tuple[int, int, Any, bool]] = []  # statement, steps before it, its whole condition, the result
        self.script = z3.Script()  # formulas already put in writing
        self.seen: dict[tuple[Any, ...], Any] = {}
        self.variables = Inputs()
        self.statuses: dict[str, tuple[str, str, int]] = {}
        self.limit = 4000
        # Who wrote each byte last: (order, steps of the path so far, statement)
        self.writers: dict[int, dict[int, tuple[int, int, int]]] = {}
        self.regions: dict[int, list[tuple[int, int, tuple[int, int, int]]]] = {}
        self.clock = 0
        self.carried: list[Any] | None = None
        self.touched: list[tuple[int, int, int]] = []
        self.decisive: dict[tuple[int, Any], tuple[int, int]] = {}  # the last flag that was tested
        self.blame: dict[tuple[int, Any], tuple[tuple[int, int], ...]] = {}

    # -- variables ---------------------------------------------------------

    def input_cells(self, source: tuple[Any, ...], data: bytes, start: int = 0) -> dict[int, Any]:
        """One variable for each byte that comes from outside."""
        prefix = "|".join(map(str, source))
        self.variables.areas.setdefault(prefix, (source, start, data))
        cells = _CELLS.setdefault(prefix, [])
        end = start + len(data)
        if len(cells) < end:
            cells += [z3.Int(f"{prefix}|{k}") for k in range(len(cells), end)]
        return dict(enumerate(cells[start:end]))

    def outside(self, source: tuple[Any, ...], value: int, allowed: set[int]) -> V.Number:
        """A whole number decided outside the program, such as RESP."""
        if len(allowed) < 2:
            return value, 0
        name = "|".join(map(str, source))
        variable = z3.Int(name)
        if name not in self.variables:
            self.variables.single[name] = source, value
            self.definitions.append(z3.Or([variable == x for x in sorted(allowed)]))
        return Sym((value, 0), variable)

    def one_of(self, source: tuple[Any, ...], data: bytes, allowed: list[bytes]) -> dict[int, Any]:
        """Input bytes that can only be one of a few codes."""
        cells = self.input_cells(source, data)
        self.definitions.append(z3.Or([z3.And([cells[k] == code[k] for k in cells]) for code in allowed]))
        return cells

    def coded(self, number: V.Number, data: bytes, codes: dict[int, bytes]) -> dict[int, Any] | None:
        """Bytes that say the same thing as a number."""
        if type(number) is not Sym:
            return None
        cells: dict[int, Any] = {}
        for k, byte in enumerate(data):
            others = [(code, text[k]) for code, text in codes.items() if text[k] != byte]
            if others:
                cells[k] = INT(byte)
                for code, other in others:
                    cells[k] = z3.If(number.num == code, INT(other), cells[k])
        return cells

    def typed(self, cells: dict[int, Any]) -> None:
        """Bytes keyed at a terminal: a character, or nothing at all."""
        for cell in cells.values():
            name = cell.name()
            self.typed_names.add(name)
            formula = _TYPED.get(name)
            if formula is None:
                formula = _TYPED[name] = z3.Or(cell == 0, z3.And(cell >= 32, cell <= 126))
            if name not in self.shapes:
                self.shapes[name] = formula
            else:
                self._shape(cell, formula)

    def at_most(self, cell: Any, limit: int) -> None:
        self.shapes.setdefault(cell.name(), z3.And(cell >= 0, cell <= limit))

    def browsing(self, name: str, at: int, count: int, stmt: Stmt | None) -> None:
        self.events.append(Event("end" if at >= count else "next", stmt, {"file": name, "at": at, "count": count}))

    def probe(self, s: Stmt, condition: Any, test: Callable[[Any], bool]) -> None:
        """The whole condition of a statement as one formula. The program
        itself stops at the first part that settles it."""
        undefined, steps, findings = self.m.undefined, len(self.path), dict(self.findings)

        def whole(c: Any) -> Any:
            if isinstance(c, (And, Or)):
                return (z3.And if isinstance(c, And) else z3.Or)(whole(c.left), whole(c.right))
            if isinstance(c, Not):
                return z3.Not(whole(c.value))
            before = len(self.path)
            result = test(c)
            found = [d.formula for d in self.path[before:] if d.kind == "branch"]
            del self.path[before:]
            if not found:
                return z3.BoolVal(result)
            return z3.And(found) if result else z3.Not(z3.And(found))

        try:
            formula = whole(condition)
            self.probes.append((s.id, steps, formula, test(condition)))
        finally:
            del self.path[steps:]
            self.m.undefined, self.findings = undefined, findings

    def all_digits(self, f: Field) -> bool:
        """Whether every byte is a digit, and it is wise to keep it so."""
        raw = f.raw()
        values = self.bytes_of(f)
        if values is not None:
            tests = [z3.And(b >= 48, b <= 57) for b in values if not isinstance(b, int)]
            if tests:
                self.decide(z3.And(tests), ("digits", _operand(f)), raw.isdigit())
        return raw.isdigit()

    def auxiliary(self, label: str, *meaning: Any) -> Any:
        """A variable named after its definition, so that the same quotient
        has the same name in every run, and in both versions of a program."""
        return z3.Int(f"!{label}{z3.digest(z3.Term(label, tuple(z3.digest(x) for x in meaning)))}")

    # -- path --------------------------------------------------------------

    def decide(self, formula: Any, site: tuple[Any, ...], result: bool, kind: str = "branch",
               edges: tuple[tuple[str, Any], ...] = ()) -> None:
        """``formula`` was found to be ``result``."""
        if isinstance(formula, bool) or len(self.path) >= self.limit:
            return
        s = self.m.stmt
        at: Any = s.id if s else -1
        if self.m.turn > 1:  # each entry a SEARCH looks at is a decision of its own
            at = at, self.m.turn
        self.path.append(Decision(formula if result else z3.Not(formula), (at, *site), result, s, kind, edges))

    def pinned(self, n: Sym) -> V.Number:
        """Give up on a formula and hold its value fixed."""
        value, scale = n[0], n[1]
        self.decide(n.num == _scaled((value, scale), n.den), ("pin",), True, "pin")
        return value, scale

    def finding(self, kind: str, message: str, stmt: Stmt | None) -> None:
        if stmt is not None:
            self.findings.setdefault((kind, stmt.id, message.split(" is ")[0]), message)

    # -- blame -------------------------------------------------------------
    # A test on a flag is not symbolic: the flag is a constant. But the flag
    # was set by some statement, reached through some decision, and that
    # decision can be turned.

    def wrote(self, block: Block, off: int, size: int) -> None:
        self.clock += 1
        stmt = self.m.stmt
        mark = (self.clock, len(self.path), stmt.id if stmt is not None else -1)
        carried, self.carried = self.carried, None
        if size <= 24:
            bytes_ = self.writers.setdefault(id(block), {})
            if carried is not None and len(carried) == size:
                for k, old in enumerate(carried):
                    bytes_[off + k] = old or mark
            else:
                for k in range(off, off + size):
                    bytes_[k] = mark
        else:
            regions = self.regions.setdefault(id(block), [])
            regions.append((off, size, mark))
            if len(regions) > 40:
                del regions[:20]

    def carry(self, source: Any, size: int) -> None:
        """A copied flag keeps the mark of whoever really set it."""
        if type(source) is Field and size <= 24 and source.size <= 24:
            bytes_ = self.writers.get(id(source.block))
            if bytes_:
                self.carried = [bytes_.get(source.off + k) if k < source.size else None for k in range(size)]

    def touch(self, v: Any) -> None:
        if type(v) is not Field or v.size > 200:
            return
        best = (0, 0, -1)
        bytes_ = self.writers.get(id(v.block))
        if bytes_:
            for k in range(v.off, v.off + v.size):
                best = max(best, bytes_.get(k, best))
        for off, size, mark in self.regions.get(id(v.block), ()):
            if off < v.off + v.size and v.off < off + size:
                best = max(best, mark)
        if best[0]:
            self.touched.append(best)

    def branched(self, s: Stmt, way: Any) -> None:
        if self.touched:
            self.decisive[s.id, way] = self.touched[-1][1:]
            self.blame[s.id, way] = tuple(sorted({(steps, writer) for _, steps, writer in self.touched}))
            self.touched = []

    # -- storage -----------------------------------------------------------

    def write(self, block: Block, off: int, size: int, cells: dict[int, Any] | None) -> None:
        shadow = block.shadow
        if shadow is None:
            shadow = block.shadow = {}
        for k in range(off, off + size):
            shadow.pop(k, None)
        if cells:
            for k, cell in cells.items():
                if k < size:
                    shadow[off + k] = cell

    def cells(self, f: Field) -> dict[int, Any]:
        shadow = f.block.shadow
        if not shadow:
            return {}
        off = f.off
        if len(shadow) < f.size:
            return {k - off: c for k, c in shadow.items() if off <= k < off + f.size}
        return {k: shadow[off + k] for k in range(f.size) if off + k in shadow}

    def snapshot(self, f: Field) -> bytes:
        return traced(f.raw(), self.cells(f))

    def piece(self, source: Any, start: int, size: int) -> dict[int, Any] | None:
        if type(source) is not Field:
            return None
        return {k - start: c for k, c in self.cells(source).items() if start <= k < start + size}

    def byte_formula(self, cell: Any) -> Any:
        """Formula of one byte, or None when it is not worth having."""
        if not isinstance(cell, tuple):
            return cell
        number, k = cell
        t = number.type
        if t.kind != NUM or t.usage != "DISPLAY":
            return None
        digits = self._digits(number)
        if digits is None:
            return None
        if t.signed and t.sign_separate:
            at = 0 if t.sign_leading else number.size - 1
            if k == at:
                return z3.If(number.expr < 0, INT(0x2D), INT(0x2B))
            return digits[k - 1 if t.sign_leading else k] + 48
        at = 0 if t.sign_leading else number.size - 1
        if t.signed and k == at:
            return digits[k] + z3.If(number.expr < 0, INT(0x70), INT(0x30))
        return digits[k] + 48

    def _digits(self, number: NumCell) -> list[Any] | None:
        """Split a number into digit variables."""
        if number.digits is None:
            count = number.size - (1 if number.type.sign_separate else 0)
            if count > 18:
                return None
            digits = [self.auxiliary("d", number.expr, count, k) for k in range(count)]
            total = z3.Sum([d * V.pow10(count - 1 - k) for k, d in enumerate(digits)]) if count > 1 else digits[0]
            magnitude = z3.If(number.expr < 0, -number.expr, number.expr) if number.type.signed else number.expr
            self.definitions += [total == magnitude, *(z3.And(d >= 0, d <= 9) for d in digits)]
            number.digits = digits
        return number.digits

    def bytes_of(self, v: Any, size: int = 0) -> list[Any] | None:
        """The bytes of an operand as formulas and constants; None if unknown."""
        if type(v) is Field:
            if v.type.kind in (NUM, FLOAT) and v.type.usage != "DISPLAY":
                return None
            raw = v.raw()
            cells = self.cells(v)
            if not cells:
                return list(self.m.text(v))
            out: list[Any] = list(raw)
            for k, cell in cells.items():
                formula = self.byte_formula(cell)
                if formula is None:
                    return None
                out[k] = formula
            if v.type.kind == NUM and v.type.signed:
                return self._unsigned(out, v.type)
            return out
        if isinstance(v, tuple):
            return None
        return list(self.m.text(v, size))

    @staticmethod
    def _unsigned(out: list[Any], t: Type) -> list[Any]:
        at = 0 if t.sign_leading else len(out) - 1
        if t.sign_separate:
            return out[1:] if t.sign_leading else out[:-1]
        last = out[at]
        if isinstance(last, int):
            out[at] = last - 0x40 if last >= 0x70 else last
        else:
            out[at] = z3.If(last >= 0x70, last - 0x40, last)
        return out

    # -- reading numbers ---------------------------------------------------

    def read_number(self, f: Field, number: V.Number) -> V.Number:
        cells = self.cells(f)
        if not cells:
            return number
        t = f.type
        first = cells.get(0)
        if len(cells) == f.size and isinstance(first, tuple):
            cell = first[0]
            if cell.size == f.size and all(isinstance(c, tuple) and c[0] is cell and c[1] == k for k, c in cells.items()):
                if same_shape(cell.type, t):
                    return self._sym(number, cell.expr, t)
        if t.kind == NUM and t.usage == "DISPLAY":
            return self._read_display(f, t, cells, number)
        if t.kind == NUM and t.usage in ("COMP", "COMP-5"):
            return self._read_binary(f, t, cells, number)
        if t.kind == NUM and t.usage == "COMP-3":
            return self._read_packed(f, t, cells, number)
        if t.kind in (ALNUM, ALPHA, GROUP) and f.size <= 18:
            raw = f.raw()
            if raw.isdigit():
                return self._read_display(f, Type(NUM, digits=f.size, symbols="9" * f.size), cells, number)
        return number

    def _sym(self, number: V.Number, expr: Any, t: Type) -> V.Number:
        if t.scale >= 0:
            return Sym(number, expr, V.pow10(t.scale))
        return Sym(number, expr * V.pow10(-t.scale), 1)

    def _signature(self, f: Field, cells: dict[int, Any], t: Type) -> tuple[Any, ...]:
        raw = f.raw()
        return (t.kind, t.usage, t.signed, t.sign_leading, t.sign_separate,
                *(_name(cells[k]) if k in cells else raw[k] for k in range(f.size)))

    def _hint(self, f: Field, cells: dict[int, Any], t: Type) -> None:
        """Tell the explorer how the program reads this part of its input."""
        first = cells.get(0)
        if first is None or isinstance(first, tuple):
            return
        source, offset = self.variables.get(first.decl().name(), (None, 0))
        if source is None or first.num_args():
            return
        for k in range(1, f.size):
            cell = cells.get(k)
            if cell is None or isinstance(cell, tuple) or self.variables.get(cell.decl().name()) != (source, offset + k):
                return
        self.hints.setdefault((source, offset, f.size), t)

    def _read_display(self, f: Field, t: Type, cells: dict[int, Any], number: V.Number) -> V.Number:
        if f.size > 38:
            return number
        self._hint(f, cells, t)
        if not _valid_display(f.raw(), t):
            # Not a number in this run; it could be one in another.
            sign_at = -1 if not t.signed else 0 if t.sign_leading else f.size - 1
            tests = []
            for k, cell in cells.items():
                b = self.byte_formula(cell)
                if b is not None and k != sign_at:
                    tests.append(z3.And(b >= 0x30, b <= 0x39))
            if tests:
                self.decide(z3.And(tests), ("digits", _operand(f)), False, "assume")
            return number
        key = self._signature(f, cells, t)
        expr = self.seen.get(key)
        if expr is None:
            raw = f.raw()
            digits: list[Any] = []
            negative: Any = False
            sign_at = -1 if not t.signed else 0 if t.sign_leading else f.size - 1
            for k in range(f.size):
                cell = cells.get(k)
                value: Any = raw[k] if cell is None else self.byte_formula(cell)
                if value is None:
                    return number
                if k == sign_at:
                    if t.sign_separate:
                        negative = value == 0x2D
                        if cell is not None and not isinstance(cell, tuple):
                            self._shape(cell, z3.Or(cell == 0x2D, cell == 0x2B))
                        continue
                    if cell is None:
                        negative = 0x70 <= value <= 0x79
                        value = value - 0x70 if negative else value - 0x30
                    else:
                        if not isinstance(cell, tuple):
                            self._shape(cell, z3.Or(z3.And(cell >= 0x30, cell <= 0x39), z3.And(cell >= 0x70, cell <= 0x79)))
                        negative = value >= 0x70
                        value = z3.If(negative, value - 0x70, value - 0x30)
                else:
                    if cell is not None and not isinstance(cell, tuple):
                        self._shape(cell, z3.And(cell >= 0x30, cell <= 0x39))
                    elif cell is None and not 0x30 <= value <= 0x39:
                        return number
                    value = value - 0x30
                digits.append(value)
            count = len(digits)
            terms = [d * V.pow10(count - 1 - k) for k, d in enumerate(digits)]
            constant = sum(x for x in terms if isinstance(x, int))
            formulas = [x for x in terms if not isinstance(x, int)]
            magnitude = z3.Sum([*formulas, INT(constant)]) if formulas else INT(constant)
            expr = magnitude if negative is False else -magnitude if negative is True else z3.If(negative, -magnitude, magnitude)
            self.seen[key] = expr
        if not _valid_display(f.raw(), t):
            return number
        return self._sym(number, expr, t)

    def _shape(self, variable: Any, formula: Any) -> None:
        if variable.num_args():
            return  # already a formula, not an input byte
        name = variable.decl().name()
        known = self.shapes.get(name)
        if known is None:
            self.shapes[name] = formula
        elif not known.eq(formula) and self.fresh_shape((name, formula.get_id())):
            self.shapes[name] = z3.And(known, formula)

    def fresh_shape(self, key: Any) -> bool:
        if ("shape", key) in self.seen:
            return False
        self.seen["shape", key] = True
        return True

    def _read_binary(self, f: Field, t: Type, cells: dict[int, Any], number: V.Number) -> V.Number:
        self._hint(f, cells, t)
        raw = f.raw()
        order = range(f.size) if t.usage == "COMP" else range(f.size - 1, -1, -1)
        total: Any = 0
        for k in order:
            cell = cells.get(k)
            value = raw[k] if cell is None else self.byte_formula(cell)
            if value is None:
                return number
            if cell is not None and not isinstance(cell, tuple):
                self._shape(cell, z3.And(cell >= 0, cell <= 255))
            total = total * 256 + value
        if isinstance(total, int):
            return number
        if t.signed:
            half, whole = 1 << (8 * f.size - 1), 1 << (8 * f.size)
            total = z3.If(total >= half, total - whole, total)
        if t.truncate:
            limit = V.pow10(t.digits)
            self.definitions.append(z3.And(total > -limit, total < limit))
        return self._sym(number, total, t)

    def _read_packed(self, f: Field, t: Type, cells: dict[int, Any], number: V.Number) -> V.Number:
        self._hint(f, cells, t)
        raw = f.raw()
        nibbles: list[Any] = []
        for k in range(f.size):
            cell = cells.get(k)
            if cell is None:
                nibbles += [raw[k] >> 4, raw[k] & 15]
                continue
            if isinstance(cell, tuple) or cell.num_args():
                return number
            key = ("nibbles", cell.decl().name())
            pair = self.seen.get(key)
            if pair is None:
                last = k == f.size - 1
                pair = self.auxiliary("h", cell, last, t.signed), self.auxiliary("l", cell, last, t.signed)
                self.seen[key] = pair
                self._shape(cell, z3.And(cell >= 0, cell <= 255))
                self.definitions += [cell == pair[0] * 16 + pair[1], pair[0] >= 0, pair[0] <= 9,
                                     (z3.Or(pair[1] == 12, pair[1] == 13) if t.signed else pair[1] == 15) if last
                                     else z3.And(pair[1] >= 0, pair[1] <= 9)]
                if k == 0 and t.digits % 2 == 0:
                    self.definitions.append(pair[0] == 0)  # not a digit of the field
            nibbles += pair
        body, mark = nibbles[:-1], nibbles[-1]
        if not raw.hex()[:-1].isdigit():
            return number
        terms = [d * V.pow10(len(body) - 1 - k) for k, d in enumerate(body)]
        total: Any = z3.Sum([INT(x) if isinstance(x, int) else x for x in terms])
        if t.signed:
            total = (-total if mark == 13 else total) if isinstance(mark, int) else z3.If(mark == 13, -total, total)
        return self._sym(number, total, t)

    # -- writing numbers ---------------------------------------------------

    def units(self, n: Sym, scale: int, rounded: bool) -> Any:
        """``n`` as an integer count of 10**-scale, cut or rounded as in the
        concrete run. The sign of the run is assumed."""
        num, den = n.num, n.den
        factor = V.pow10(scale) if scale >= 0 else 1
        den *= V.pow10(-scale) if scale < 0 else 1
        g = gcd(factor, den)
        num, den = num * (factor // g) if factor // g != 1 else num, den // g
        if den == 1:
            return num
        negative = n[0] < 0
        q, r = (self.auxiliary(x, num, den, rounded, negative) for x in "qr")
        if rounded:
            num = num - den // 2 if negative else num + den // 2
        if negative:
            self.decide(n.num <= 0, ("sign", scale), True, "assume")
            self.definitions += [num == q * den + r, r <= 0, r > -den]
        else:
            self.decide(n.num >= 0, ("sign", scale), True, "assume")
            self.definitions += [num == q * den + r, r >= 0, r < den]
        return q

    def stored(self, number: V.Number, target: Field, rounded: bool, keep: bool, data: bytes | None) -> dict[int, Any] | None:
        """Shadow of an arithmetic result, plus the decision "it fits"."""
        if not isinstance(number, Sym):
            return None
        t = target.type
        if t.kind == FLOAT:
            return None
        if t.kind not in (NUM, NEDIT):
            return self._number_cells(t, target.size, number.num, number[0] < 0) if number.den == 1 else None
        expr = self.units(number, t.scale, rounded)
        limit = V.pow10(t.digits + min(t.scale, 0)) if t.truncate or t.usage in ("DISPLAY", "COMP-3") or t.kind == NEDIT else (
            1 << (8 * target.size - (1 if t.signed else 0)))
        value = V.rescale((number[0], number[1]), t.scale, rounded)
        fits = -limit < value < limit
        edges: tuple[tuple[str, Any], ...] = ()
        if rounded:
            # Halves are where ways of rounding part: 2.5 gives 3 in COBOL
            # and 2 in languages that round halves to even.
            up, down = (V.pow10(t.scale), 1) if t.scale >= 0 else (1, V.pow10(-t.scale))
            half = self.auxiliary("half", number.num, up, number.den, down)
            edges = (("half", z3.And(number.num * (2 * up) == (half * 4 + 1) * (number.den * down), half >= 0)),)
        self.decide(z3.And(expr < limit, expr > -limit), ("fits", target.off if target.item is None else target.item.name, keep), fits,
                    "branch" if keep else "assume", edges)
        if data is None or not fits:
            return None
        if not t.signed and t.kind == NUM:
            self.decide(expr >= 0, ("unsigned",), value >= 0, "assume")
            if value < 0:
                expr = -expr
        return self._number_cells(t, target.size, expr, value < 0)

    @staticmethod
    def _number_cells(t: Type, size: int, expr: Any, negative: bool) -> dict[int, Any]:
        cell = NumCell(t, size, expr, negative)
        return {k: (cell, k) for k in range(size)}

    # -- MOVE --------------------------------------------------------------

    def moved(self, source: Any, target: Field, data: bytes) -> dict[int, Any] | None:
        t = target.type
        self.carry(source, target.size)
        if isinstance(source, Sym):
            if t.kind in (NUM, NEDIT):
                return self.stored(source, target, False, False, data)
            return None
        if type(source) is not Field:
            return None
        cells = self.cells(source)
        if not cells:
            return None
        s = source.type
        text = (GROUP, ALNUM, ALPHA)
        raw_copy = s.kind == GROUP or t.kind == GROUP or (s.kind in (*text, AEDIT, NEDIT) and t.kind in text)
        if raw_copy:
            if t.justified and t.kind != GROUP:
                shift = target.size - source.size
                return {k + shift: c for k, c in cells.items() if k + shift >= 0}
            return cells
        if s.kind == NUM and t.kind in text:
            if s.usage != "DISPLAY" or s.signed or t.justified:
                values = self.bytes_of(source) if s.usage == "DISPLAY" and not t.justified else None
                if values is None:
                    return None
                return {k: v for k, v in enumerate(values) if not isinstance(v, int) and k < target.size} or None
            return cells
        if t.kind in (NUM, NEDIT):
            if s.kind in (NUM, NEDIT) and same_shape(s, t) and source.size == target.size and t.kind == NUM:
                return cells
            if s.kind in (ALNUM, ALPHA, GROUP):
                raw = source.raw()
                if source.size > 18:
                    return None
                values = self.bytes_of(source)
                if values is not None:
                    tests = [z3.And(b >= 48, b <= 57) for b in values if not isinstance(b, int)]
                    self.decide(z3.And(tests), ("digits", _operand(source)), raw.isdigit(), "assume")
                if not raw.isdigit():
                    return None
            if s.kind not in (NUM, NEDIT) and not source.raw().isdigit():
                return None
            number = V.read_number(source.raw(), s) if s.kind in (NUM, NEDIT) else (int(source.raw()), 0)
            sym = self.read_number(source, number)
            return self.stored(sym, target, False, False, data) if isinstance(sym, Sym) else None
        return None

    # -- text operations ---------------------------------------------------

    def replaced(self, f: Field, clauses: list[tuple[str, bytes, bytes, bool]], before: bytes, after: bytes) -> dict[int, Any]:
        """INSPECT REPLACING or CONVERTING. ``clauses`` holds (kind, old, new,
        whole field). Single characters are followed exactly."""
        cells = self.cells(f)
        if f.type.kind == NUM and f.type.signed:
            return {}
        simple = all(kind == "ALL" and len(old) == 1 and whole for kind, old, _, whole in clauses)
        out = {}
        for k, cell in cells.items():
            if simple:
                formula = value = self.byte_formula(cell)
                if value is None:
                    continue
                for _, old, new, _ in reversed(clauses):
                    formula = z3.If(value == old[0], INT(new[0]), formula)
                out[k] = formula
            elif before[k] == after[k]:
                out[k] = cell
        return out

    def counted(self, f: Field, rules: list[Any], counts: list[V.Number]) -> list[V.Number]:
        """INSPECT TALLYING of single characters. ``rules`` holds (kind,
        text, from, to); the first rule that fits a character counts it."""
        cells = self.cells(f)
        alone = len(rules) == 1
        if not cells or any(len(text) != (kind != "CHARACTERS") or kind == "TRAILING" or kind == "LEADING" and not alone for kind, text, *_ in rules):
            return counts
        raw = f.raw()
        parts: list[list[Any]] = [[] for _ in rules]
        led: list[Any] = []
        for k, c in enumerate(raw):
            value = self.byte_formula(cells[k]) if k in cells else c
            if value is None:
                value = c
            before: list[Any] = []
            for (kind, text, low, high), part in zip(rules, parts):
                if not low <= k < high:
                    continue
                fits = True if kind == "CHARACTERS" else value == text[0]
                if kind == "LEADING":
                    led.append(fits)
                    fits = False if any(x is False for x in led) else z3.And([x for x in led if x is not True] or [True])
                earlier = [x for x in before if x is not False]
                clear = False if any(x is True for x in earlier) else z3.And([*map(z3.Not, earlier), fits]) if earlier else fits
                if fits is False or clear is False:
                    continue
                part.append(z3.If(clear, INT(1), INT(0)))
                before.append(fits)
        out: list[V.Number] = []
        for number, part in zip(counts, parts):
            total = z3.Sum(part) if part else 0
            out.append(number if isinstance(total, int) else Sym(number, total))
        return out

    def function(self, name: str, args: list[Any], result: Any) -> Any:
        """Formula of an intrinsic function, for those met in validations."""
        if not args or type(args[0]) is not Field:
            return result
        f = args[0]
        cells = self.cells(f)
        if not cells:
            return result
        raw = f.raw()
        if name in ("UPPER-CASE", "LOWER-CASE"):
            low, high, shift = (97, 122, -32) if name == "UPPER-CASE" else (65, 90, 32)
            shadow = {}
            for k, cell in cells.items():
                b = self.byte_formula(cell)
                if b is not None:
                    shadow[k] = z3.If(z3.And(b >= low, b <= high), b + shift, b)
            result.block.shadow = shadow
        elif name == "TRIM":
            start = len(raw) - len(raw.lstrip()) if len(args) < 2 or getattr(args[1], "value", "") == "LEADING" else 0
            result.block.shadow = {k - start: c for k, c in cells.items() if 0 <= k - start < result.size}
        elif name == "REVERSE":
            result.block.shadow = {len(raw) - 1 - k: c for k, c in cells.items()}
        elif name in ("TEST-NUMVAL", "TEST-NUMVAL-C") and f.size <= 30:
            values = [self.byte_formula(cells[k]) if k in cells else c for k, c in enumerate(raw)]
            if all(v is not None for v in values):
                digit = [z3.And(v >= 48, v <= 57) if not isinstance(v, int) else 48 <= v <= 57 for v in values]
                blank = [v == 32 for v in values]
                if result[0]:
                    # Not a number: it would be one with digits, then spaces.
                    shapes = [z3.And([*digit[:k], *blank[k:]]) for k in range(1, len(values) + 1)]
                    self.decide(z3.Or(shapes), ("number", _operand(f)), False)
                else:
                    self.decide(z3.And([d if 48 <= c <= 57 else v == c for d, v, c in zip(digit, values, raw)]),
                                ("number", _operand(f)), True)
        elif name in ("NUMVAL", "NUMVAL-C") and isinstance(result, tuple):
            text = raw.rstrip(b" ")
            if name == "NUMVAL" and len(raw) <= 60 and (text.isdigit() and len(text) <= LENGTHS or not is_number(raw)):
                values = [self.byte_formula(cells[k]) if k in cells else c for k, c in enumerate(raw)]
                if all(v is not None for v in values):
                    # Digits then spaces: any number of them, up to a limit.
                    digit = [z3.And(v >= 48, v <= 57) if not isinstance(v, int) else 48 <= v <= 57 for v in values]
                    blank = [v == 32 for v in values]
                    sizes = range(1, min(LENGTHS, len(values)) + 1)
                    self.decide(z3.Or([z3.And([*digit[:k], *blank[k:]]) for k in sizes]), ("number", _operand(f)), text.isdigit())
                    if not text.isdigit():
                        return result
                    total = INT(0)
                    value = INT(0)
                    for k in sizes:
                        value = value * 10 + (values[k - 1] - 48)
                        total = z3.If(digit[k - 1], value, total) if k == 1 else z3.If(z3.And(digit[:k]), value, total)
                    return Sym(result, total)
            # The layout of the text is held fixed: a digit stays a digit.
            digits, places, seen = [], 0, False
            for k, c in enumerate(raw):
                b = self.byte_formula(cells[k]) if k in cells else c
                if b is None:
                    return result
                if 48 <= c <= 57:
                    digits.append(b - 48)
                    places += seen
                    if not isinstance(b, int):
                        self.decide(z3.And(b >= 48, b <= 57), ("numval", k), True, "assume")
                else:
                    seen = seen or c == 46
                    if not isinstance(b, int):
                        self.decide(b == c, ("numval", k), True, "assume")
            if 0 < len(digits) <= 38:
                total = z3.Sum([INT(0), *(d * V.pow10(len(digits) - 1 - k) for k, d in enumerate(digits))])
                return Sym(result, -total if b"-" in raw else total, V.pow10(places))
        return result

    # -- comparisons -------------------------------------------------------

    def relation(self, c: Rel, left: Any, right: Any, result: bool) -> None:
        self.touch(left)
        self.touch(right)
        if not self._is_symbolic(left) and not self._is_symbolic(right):
            return
        formula = self.compare(c.op, left, right)
        if formula is not None:
            self.decide(formula, ("rel", c.op, _operand(left), _operand(right)), result, edges=self._edges(c.op, left, right))

    def condition(self, subject: Field, low: Any, high: Any, result: bool) -> None:
        self.touch(subject)
        if not self._is_symbolic(subject):
            return
        formula = self.compare("=", subject, low) if high is None else None
        if high is not None:
            x, y = self.compare(">=", subject, low), self.compare("<=", subject, high)
            formula = z3.And(x, y) if x is not None and y is not None else None
        if formula is not None:
            edges = () if high is None else (*self._edges(">=", subject, low), *((n + " high", x) for n, x in self._edges("<=", subject, high)))
            self.decide(formula, ("cond", _operand(subject), _operand(low), _operand(high)), result, edges=edges)

    def _edges(self, op: str, left: Any, right: Any) -> tuple[tuple[str, Any], ...]:
        """Where a slightly wrong comparison would show: at equality, one unit
        away, and on both sides."""
        out = []
        m = self.m
        zero = lambda v: type(v) is Fig and v.name == "ZERO"
        if (m.is_numeric(left) or zero(left)) and (m.is_numeric(right) or zero(right)):
            m.comparing = True
            (p, dp), (q, dq) = fraction(m.number(left)), fraction(m.number(right))
            m.comparing = False
            a, b = p * dq if dq != 1 else p, q * dp if dp != 1 else q
            unit = max(dp, dq) and dp * dq // max(dp, dq)
            for name, shift in (("equal", 0), ("above", unit), ("below", -unit)):
                formula = a == b + shift
                if not isinstance(formula, bool):
                    out.append((name, formula))
        elif op not in ("=", "<>"):
            for name, relation in (("equal", "="), ("above", ">"), ("below", "<")):
                formula = self.compare(relation, left, right)
                if formula is not None:
                    out.append((name, formula))
        return tuple(out)

    def _is_symbolic(self, v: Any) -> bool:
        if isinstance(v, Sym):
            return True
        return type(v) is Field and bool(v.block.shadow) and bool(self.cells(v))

    def compare(self, op: str, a: Any, b: Any) -> Any:
        m = self.m
        an, bn = m.is_numeric(a), m.is_numeric(b)
        zero = lambda v: type(v) is Fig and v.name == "ZERO"
        if (an or zero(a)) and (bn or zero(b)):
            m.comparing = True
            x, y = m.number(a), m.number(b)
            m.comparing = False
            if not isinstance(x, Sym) and not isinstance(y, Sym):
                return None
            (p, dp), (q, dq) = fraction(x), fraction(y)
            return _order(op, p * dq if dq != 1 else p, q * dp if dp != 1 else q)
        size = max(_size(a), _size(b))
        x, y = self.bytes_of(a, size), self.bytes_of(b, size)
        if x is None or y is None:
            return None
        x += [32] * (size - len(x))
        y += [32] * (size - len(y))
        pairs = list(zip(x, y))
        if op in ("=", "<>"):
            if any(isinstance(p, int) and isinstance(q, int) and p != q for p, q in pairs):
                return None
            same = [p == q for p, q in pairs if not (isinstance(p, int) and isinstance(q, int))]
            if not same:
                return None
            formula = z3.And(same) if len(same) > 1 else same[0]
            return formula if op == "=" else z3.Not(formula)
        if m.collating_table() is not None or len(pairs) > MAX_ORDER * 8:
            return None
        less, equal = [], []
        for p, q in pairs[:MAX_ORDER]:
            both = isinstance(p, int) and isinstance(q, int)
            if not both or p < q:
                less.append(z3.And([*equal, _bool(p < q)]) if equal else _bool(p < q))
            if both:
                if p != q:
                    equal.append(z3.BoolVal(False))
                    break
            else:
                equal.append(p == q)
        lt = z3.Or(less) if less else z3.BoolVal(False)
        eq = z3.And(equal) if equal else z3.BoolVal(True)
        return {"<": lt, "<=": z3.Or(lt, eq), ">": z3.Not(z3.Or(lt, eq)), ">=": z3.Not(lt)}[op]

    def sign(self, number: V.Number, name: str, result: bool) -> None:
        if isinstance(number, Sym):
            formula = number.num > 0 if name == "POSITIVE" else number.num < 0 if name == "NEGATIVE" else number.num == 0
            self.decide(formula, ("sign", name), result)

    def class_test(self, c: IsClass, f: Any, result: bool) -> None:
        if type(f) is not Field:
            return
        self.touch(f)
        cells = self.cells(f)
        if not cells:
            return
        t = f.type
        raw = f.raw()
        tests = []
        sign_at = -1
        if c.name == "NUMERIC" and t.kind == NUM and t.usage == "DISPLAY" and t.signed:
            sign_at = 0 if t.sign_leading else f.size - 1
        elif c.name == "NUMERIC" and t.kind == NUM and t.usage == "COMP-3":
            self._packed_test(f, cells, result)
            return
        elif c.name == "NUMERIC" and t.kind == NUM and t.usage != "DISPLAY":
            return
        for k, cell in cells.items():
            if isinstance(cell, tuple):
                if c.name == "NUMERIC" and cell[0].type.kind == NUM and cell[0].type.usage == "DISPLAY":
                    continue
                return
            tests.append(_class_formula(c.name, cell, k == sign_at, t, self.m))
        if not tests:
            return
        if any(k not in cells and not _class_member(c.name, raw[k], k == sign_at, self.m) for k in range(f.size)):
            return
        self.decide(z3.And(tests) if len(tests) > 1 else tests[0], ("class", c.name, _operand(f)), result, "branch")
        if c.name == "NUMERIC":
            self._hint(f, cells, t if t.kind == NUM else Type(NUM, digits=f.size, symbols="9" * f.size))

    def _packed_test(self, f: Field, cells: dict[int, Any], result: bool) -> None:
        t, raw = f.type, f.raw()
        if any(isinstance(cell, tuple) or cell.num_args() for cell in cells.values()):
            return
        tests = []
        for k in range(f.size):
            marks = (12, 13) if t.signed else (15,)
            if k in cells:
                cell = cells[k]
                self._shape(cell, z3.And(cell >= 0, cell <= 255))
                if k == 0 and t.digits % 2 == 0:
                    self.definitions.append(z3.Or(cell < 16, cell >= 160))  # compilers part ways on the half that is not used
                tests.append(z3.Or([cell == 16 * h + m for h in range(10) for m in marks] if k == f.size - 1 else
                                   [z3.And(cell >= 16 * h, cell <= 16 * h + 9) for h in range(10)]))
            elif raw[k] >> 4 > 9 or (raw[k] & 15 not in marks if k == f.size - 1 else raw[k] & 15 > 9):
                return
        self.decide(z3.And(tests) if len(tests) > 1 else tests[0], ("class", "NUMERIC", _operand(f)), result, "branch")

    def choice(self, e: Any, k: int, count: int) -> None:
        n = self.m.number(e)
        if isinstance(n, Sym):
            inside = 1 <= k <= count
            formula = n.num == k * n.den if inside else z3.Or(n.num < n.den, n.num > count * n.den)
            self.decide(formula, ("choice", k if inside else 0), True)

    def index(self, name: str, n: V.Number, k: int, maximum: int) -> None:
        """A subscript that comes from the input. The element is the one of
        this run; other elements are worth a visit."""
        if isinstance(n, Sym):
            others = [v for v in range(maximum + 2) if v != k]
            if len(others) > 24:
                others = [*others[:12], *others[-4:]]
            self.decide(n.num == k * n.den, ("index", name), True, "pin", tuple((f"element {v}", n.num == v * n.den) for v in others))

    def times(self, e: Any, count: int) -> None:
        n = self.m.number(e)
        if isinstance(n, Sym):
            self.decide(n.num > 0, ("times",), count > 0)
            if count > 0:
                self.decide(n.num == count * n.den, ("count",), True, "pin")

    # -- inputs ------------------------------------------------------------

    def accepted(self, target: Field, line: bytes) -> None:
        self.events.append(Event("accept", self.m.stmt, {"size": target.size, "item": target.item}))

    def reading(self, handle: Any, at: int, count: int) -> None:
        self.events.append(Event("end" if at >= count else "next", self.m.stmt, {"file": handle.path(self.m), "at": at, "count": count}))

    def lookup(self, handle: Any, block: Block, off: int, size: int, which: int, wanted: bytes) -> None:
        """A record is looked up by key. The key may have to match, or not to
        match, any record of the file."""
        key = Field(block, off, size, TEXT)
        records = handle.data.records if handle.data is not None else []
        offset = handle.data.keys[which][0] if handle.data is not None and handle.data.keys else 0
        found = any(r[offset : offset + size] == wanted for r in records)
        self.events.append(Event("found" if found else "missing", self.m.stmt,
                                 {"file": handle.path(self.m), "offset": offset, "size": size, "key": wanted}))
        mine = self.bytes_of(key)
        if mine is None:
            return
        for n, record in enumerate(records[:6]):
            cells = getattr(record, "cells", None) or {}
            theirs: list[Any] = list(record[offset : offset + size])
            for k in range(size):
                if offset + k in cells:
                    formula = self.byte_formula(cells[offset + k])
                    if formula is None:
                        break
                    theirs[k] = formula
            else:
                if any(isinstance(p, int) and isinstance(q, int) and p != q for p, q in zip(mine, theirs)):
                    continue
                same = [p == q for p, q in zip(mine, theirs) if not (isinstance(p, int) and isinstance(q, int))]
                if same:
                    self.decide(z3.And(same) if len(same) > 1 else same[0], ("key", handle.entry.name, n),
                                record[offset : offset + size] == wanted)

    def status_cells(self, handle: Any, status: str) -> dict[int, Any] | None:
        """The outcome of a file operation is an input too: any test of it can
        be turned round by making the operation fail."""
        operation = handle.operation
        if operation is None:
            return None
        path, verb, count = operation
        source = ("status", path, verb, count)
        cells = self.input_cells(source, status.encode())
        name = "|".join(map(str, source))
        if name not in self.statuses:
            self.statuses[name] = operation
            allowed = {status, *FAILURES[verb]}
            if self.m.faults.get(operation) is not None:
                allowed.add("00")
            a, b = cells[0], cells[1]
            self.definitions.append(z3.Or([z3.And(a == ord(x[0]), b == ord(x[1])) for x in sorted(allowed)]))
        return cells


# FILE STATUS values a real system can return at any time.
FAILURES = {
    "OPEN": ("30", "35", "37", "39", "90"), "CLOSE": ("30", "90"), "READ": ("30", "90"), "START": ("30", "90"),
    "WRITE": ("30", "34", "90"), "REWRITE": ("23", "30", "90"), "DELETE": ("23", "30", "90"),
}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


_TYPED: dict[str, Any] = {}


def same_shape(a: Type, b: Type) -> bool:
    return (a.kind == b.kind and a.usage == b.usage and a.scale == b.scale and a.signed == b.signed
            and a.sign_leading == b.sign_leading and a.sign_separate == b.sign_separate)


def _scaled(n: V.Number, den: int) -> int:
    value, scale = n
    top = value * den
    return top // V.pow10(scale) if scale >= 0 else top * V.pow10(-scale)


def _name(cell: Any) -> Any:
    return (id(cell[0]), cell[1]) if isinstance(cell, tuple) else cell.get_id()


def _operand(v: Any) -> Any:
    """A stable description of an operand, to recognise a decision later."""
    if type(v) is Field:
        return v.label or (v.item.name if v.item is not None else f"{v.block.name}+{v.off}:{v.size}")
    if type(v) is Num:
        return v.text
    if type(v) is Str:
        return "literal", v.value
    if type(v) is Fig:
        return v.name
    return None


def _size(v: Any) -> int:
    if type(v) is Field:
        return v.size - (1 if v.type.sign_separate else 0)
    if type(v) is Str and not v.all:
        return len(v.value)
    if type(v) is Num:
        return v.digits
    return 0


def _bool(x: Any) -> Any:
    return z3.BoolVal(x) if isinstance(x, bool) else x


def _order(op: str, a: Any, b: Any) -> Any:
    return {"=": lambda: a == b, "<>": lambda: a != b, "<": lambda: a < b, ">": lambda: a > b, "<=": lambda: a <= b,
            ">=": lambda: a >= b}[op]()


def _valid_display(raw: bytes, t: Type) -> bool:
    return V.display_digits(raw, t)[0].isdigit()


def _class_formula(name: str, c: Any, sign: bool, t: Type, m: Machine) -> Any:
    if name == "NUMERIC":
        if sign and t.sign_separate:
            return z3.Or(c == 0x2B, c == 0x2D)
        digit = z3.And(c >= 0x30, c <= 0x39)
        return z3.Or(digit, z3.And(c >= 0x70, c <= 0x79)) if sign else digit
    upper, lower = z3.And(c >= 65, c <= 90), z3.And(c >= 97, c <= 122)
    if name == "ALPHABETIC":
        return z3.Or(upper, lower, c == 32)
    if name == "ALPHABETIC-UPPER":
        return z3.Or(upper, c == 32)
    if name == "ALPHABETIC-LOWER":
        return z3.Or(lower, c == 32)
    return z3.Or([c == x for x in sorted(m.class_bytes(name))])


def _class_member(name: str, c: int, sign: bool, m: Machine) -> bool:
    if name == "NUMERIC":
        return 0x30 <= c <= 0x39 or (sign and (0x70 <= c <= 0x79 or c in (0x2B, 0x2D)))
    if name == "ALPHABETIC":
        return 65 <= c <= 90 or 97 <= c <= 122 or c == 32
    if name == "ALPHABETIC-UPPER":
        return 65 <= c <= 90 or c == 32
    if name == "ALPHABETIC-LOWER":
        return 97 <= c <= 122 or c == 32
    return c in m.class_bytes(name)
