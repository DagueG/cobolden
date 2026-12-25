"""The COBOL machine: runs a syntax tree on byte-exact storage.

It exists so that a path through a program can be observed: which statements
ran, which way each decision went, and from which input bytes the operands of
that decision came. GnuCOBOL remains the judge of what a program does; this
module is checked against it (see bench/nist).
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from . import values as V
from .ast import (
    AddressOf,
    And,
    Bin,
    CondName,
    Fig,
    Func,
    IsClass,
    IsSign,
    LengthOf,
    Neg,
    Not,
    Num,
    Or,
    ProcRef,
    Program,
    Ref,
    Rel,
    Stmt,
    Str,
    Truth,
)
from .layout import (
    AEDIT,
    ALNUM,
    ALPHA,
    FLOAT,
    GNU,
    GROUP,
    INDEX,
    NEDIT,
    NUM,
    POINTER,
    TEXT,
    Dialect,
    IndexName,
    Item,
    Layout,
    Storage,
    Type,
)

FIG_BYTE = {"ZERO": 0x30, "SPACE": 0x20, "HIGH-VALUE": 0xFF, "LOW-VALUE": 0x00, "QUOTE": 0x22, "NULL": 0x00}
SMALL = 24  # entries of a table that are worth a visit each
NUMERIC_KINDS = frozenset((NUM, FLOAT, INDEX, POINTER))
INTEGER = Type(NUM, "COMP-5", digits=9, signed=True, truncate=False)

NEXT, STOP, LEAVE, EXIT_PARAGRAPH, EXIT_SECTION, EXIT_PERFORM, CYCLE = (
    "next", "stop", "leave", "exit-paragraph", "exit-section", "exit-perform", "cycle")


class Fault(Exception):
    """The program did something a real run would crash on."""

    def __init__(self, kind: str, message: str, stmt: Stmt | None = None):
        where = f"{stmt.file}:{stmt.line}: " if stmt else ""
        super().__init__(where + message)
        self.kind, self.message, self.stmt = kind, message, stmt


class NotModelled(Exception):
    """Something this machine does not implement."""


ENDLESS_TEXT = " is called without end"


class StepLimit(Exception):
    pass


class Unwind:
    """Control reached the end of an outer PERFORM."""

    __slots__ = ("depth",)

    def __init__(self, depth: int):
        self.depth = depth


class Block:
    """A piece of storage. ``shadow`` is used by the symbolic layer."""

    __slots__ = ("data", "name", "shadow")

    def __init__(self, size: int, name: str = ""):
        self.data = bytearray(size)
        self.name = name
        self.shadow: Any = None


@dataclass(slots=True)
class Field:
    block: Block
    off: int
    size: int
    type: Type
    item: Item | None = None
    label: str = ""  # for a part of a field

    def raw(self) -> bytes:
        return bytes(self.block.data[self.off : self.off + self.size])


def temp(data: bytes, t: Type = TEXT) -> Field:
    block = Block(0)
    block.data = bytearray(data)
    return Field(block, 0, len(data), t)


# --------------------------------------------------------------------------
# One activation of a program
# --------------------------------------------------------------------------


@dataclass(slots=True, eq=False)
class Instance:
    program: Program
    layout: Layout
    outer: Instance | None
    places: dict[int, tuple[Block, int]] = field(default_factory=dict)  # id(storage) -> where
    indexes: dict[str, Field] = field(default_factory=dict)
    altered: dict[int, int] = field(default_factory=dict)
    fresh: bool = True
    active: bool = False
    labels: dict[tuple[str, str], tuple[int, int]] = field(default_factory=dict)
    files: dict[str, Any] = field(default_factory=dict)
    linage: dict[str, Field] = field(default_factory=dict)
    ranges: dict[int, tuple[int, int]] = field(default_factory=dict)
    segments: dict[int, int] = field(default_factory=dict)  # paragraph -> independent segment
    segment: int = 0
    frames: list[int] = field(default_factory=list)  # last paragraph of each active PERFORM


class Machine:
    def __init__(self, programs: list[Program], dialect: Dialect = GNU, disk: Any = None, stdin: list[bytes] | None = None,
                 max_steps: int = 5_000_000):
        from .files import Disk

        self.dialect = dialect
        self.library: dict[str, tuple[Program, Program | None]] = {}
        self.disk = disk if disk is not None else Disk()
        self.stdin = list(stdin or [])
        self.stdout: list[bytes] = []
        self._line = b""
        self.max_steps = max_steps
        self.steps = 0
        # Set when a number is read from bytes that are not one. IBM machines
        # abend there (S0C7) and compilers differ: such a run proves nothing.
        self.undefined = False
        self.comparing = False
        self.uncut: dict[tuple[int, int], tuple[bytes, V.Number]] | None = None  # see mutants.py
        self.addresses: dict[int, tuple[Block, int]] = {}  # pointers in use
        self.instances: dict[int, Instance] = {}
        self.external: dict[str, Block] = {}
        self.registers = {
            "RETURN-CODE": temp(bytes(4), INTEGER), "TALLY": temp(bytes(4), Type(NUM, "COMP-5", digits=5, truncate=False)),
            "SORT-RETURN": temp(bytes(4), INTEGER), "SORT-STATUS": temp(bytes(2)),
            "WHEN-COMPILED": temp(b"12/24/2600.00.00"), "DEBUG-ITEM": temp(b" " * 90),
        }
        self.switches = [False] * 37
        self.hooks: dict[str, Callable[[Machine, list[Any]], int | None]] = {}
        self.exec_hook: Callable[[Machine, Stmt], Any] | None = None
        self.clock: dict[str, str] = {}
        self.covered: set[int] = set()
        self.branches: set[tuple[int, Any]] = set()
        self.uses: set[tuple[int, str, int, int]] = set()  # entries of small tables: statement, name, which one, out of how many
        self.received: dict[tuple[str, int, int], Any] = {}  # where each answer of an EXEC went
        self.turn = 0  # entry a SEARCH is at
        self.stmt: Stmt | None = None
        self.inst: Instance = None  # type: ignore[assignment]
        self.stack: list[Instance] = []
        self.symbolic: Any = None  # see concolic.py
        self.ops: Any = V  # arithmetic; the symbolic layer brings its own
        self.exit_status = 0
        self.sort_runs: dict[str, Any] = {}
        self.shared: dict[str, Any] = {}  # EXTERNAL files
        self.operations: dict[tuple[str, str], int] = {}
        self.faults: dict[tuple[str, str, int], str] = {}  # (file, verb, n-th time) -> FILE STATUS
        for p in programs:
            self.add(p)
        self._exec: dict[str, Callable[[Stmt], Any]] = {
            name[2:].upper().replace("_", "-"): getattr(self, name) for name in dir(self) if name.startswith("x_")
        }

    # -- program management --------------------------------------------

    def add(self, program: Program, owner: Program | None = None) -> None:
        if owner is None:
            self.library[program.name] = (program, None)
        for child in program.nested:
            self.add(child, program)

    def instance(self, program: Program) -> Instance:
        got = self.instances.get(id(program))
        if got is not None:
            return got
        outer = self.instance(program.parent) if program.parent else None
        layout = program.layouts.get(self.dialect.name)
        if layout is None:
            layout = Layout(program, self.dialect, outer.layout if outer else None)
            layout.finish()
            program.layouts[self.dialect.name] = layout
        inst = Instance(program, layout, outer)
        self.instances[id(program)] = inst
        for storage in layout.storages:
            if storage.section == "LINKAGE":
                continue
            if storage.external:
                block = self.external.get(storage.external)
                if block is None:
                    block = Block(storage.size, storage.name)
                    block.data[:] = b" " * storage.size
                    self.external[storage.external] = block
                    self._initial_values(storage, block, inst)
                elif len(block.data) < storage.size:
                    block.data.extend(b" " * (storage.size - len(block.data)))
            else:
                block = Block(storage.size, storage.name)
            inst.places[id(storage)] = (block, 0)
        for name in layout.indexes:
            inst.indexes[name] = temp((1).to_bytes(4, "little"), Type(INDEX, "INDEX", digits=9, signed=True))
        for f in program.files.values():
            if f.linage:
                inst.linage[f.name] = temp(bytes(4), INTEGER)
        self._labels(inst)
        return inst

    def _labels(self, inst: Instance) -> None:
        p = inst.program
        if any(s.segment >= 50 for s in p.sections):
            inst.segments = {k: s.segment for s in p.sections for k in range(s.first, s.last + 1)}
        for s in p.sections:
            if s.name and s.last >= s.first:
                inst.labels.setdefault((s.name, ""), (s.first, s.last))
        for q in p.paragraphs:
            if q.name:
                inst.labels.setdefault((q.name, q.section), (q.index, q.index))
        for q in p.paragraphs:
            if q.name:
                inst.labels.setdefault((q.name, ""), (q.index, q.index))

    def _initialise(self, inst: Instance) -> None:
        for storage in inst.layout.storages:
            if storage.section in ("LINKAGE", "FILE") or storage.external:
                continue  # record areas start as binary zeros
            block, _ = inst.places[id(storage)]
            if block.shadow is not None:
                block.shadow = None
            self._initial_values(storage, block, inst)
        for name in inst.indexes:
            self.put(inst.indexes[name], (1).to_bytes(4, "little"))
        inst.altered.clear()
        if not inst.files:
            from .files import Handle

            for f in inst.program.files.values():
                if f.external:
                    inst.files[f.name] = self.shared.setdefault(f.name, Handle(f))
                else:
                    inst.files[f.name] = Handle(f)

    def _initial_values(self, storage: Storage, block: Block, inst: Instance) -> None:
        previous = getattr(self, "inst", None)
        self.inst = inst
        self._short = storage.section.startswith("LOCAL")
        try:
            for k, record in enumerate(storage.records):
                if k == 0:
                    self._default(record.root, block, 0)
                self._values(record.root, block, 0)
        finally:
            self.inst = previous  # type: ignore[assignment]

    def _times(self, item: Item) -> int:
        """GnuCOBOL prepares only the first entry of a table of variable
        length that is in LOCAL-STORAGE."""
        return 1 if self._short and item.entry.depending is not None else item.entry.occurs or 1

    def _default(self, item: Item, block: Block, base: int) -> None:
        for k in range(self._times(item)):
            at = base + k * item.size
            if item.type.kind == GROUP:
                block.data[at + item.offset : at + item.offset + item.size] = bytes(item.size)
                for child in item.children:
                    if not child.entry.redefines:
                        self._default(child, block, at)
            else:
                block.data[at + item.offset : at + item.offset + item.size] = default_bytes(item.type, item.size)

    def _values(self, item: Item, block: Block, base: int) -> None:
        value = item.entry.value
        for k in range(self._times(item)):
            at = base + k * item.size
            if value is not None:
                target = Field(block, at + item.offset, item.size, item.type, item)
                if item.type.kind != GROUP and item.type.kind not in NUMERIC_KINDS and isinstance(value, (Str, Fig)):
                    target.type = TEXT  # VALUE is neither edited nor justified
                self._store_initial(value, target)
            for child in item.children:
                self._values(child, block, at)

    def _store_initial(self, value: Any, target: Field) -> None:
        if isinstance(value, Num) and target.type.kind in NUMERIC_KINDS:
            data = V.write_number(V.from_decimal(value.value), target.size, target.type)
            target.block.data[target.off : target.off + target.size] = data  # type: ignore[assignment]
        else:
            self.move(value, target)

    # -- running ---------------------------------------------------------

    def run(self, name: str = "", args: list[Any] = ()) -> int:
        program = self.library[name][0] if name else next(iter(self.library.values()))[0]
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(max(limit, 20000))
        try:
            self.call_program(program, list(args))
        finally:
            sys.setrecursionlimit(limit)
            if self._line:
                self.stdout.append(self._line)
                self._line = b""
        self.close_all()
        return V.read_number(self.registers["RETURN-CODE"].raw(), INTEGER)[0]

    def close_all(self) -> None:
        for inst in self.instances.values():
            for handle in inst.files.values():
                handle.shut(self)

    def call_program(self, program: Program, args: list[Any]) -> str:
        inst = self.instance(program)
        if inst.active:
            raise Fault("recursion", f"recursive CALL of {program.name}", self.stmt)
        if inst.fresh or program.initial:
            self._initialise(inst)
            inst.fresh = False
        for k, (_, name) in enumerate(program.using):
            records = [r for r in inst.layout.records if r.root.name == name]
            if not records:
                raise Fault("linkage", f"{name} in USING is not in the LINKAGE SECTION", self.stmt)
            storage = records[0].storage
            if k < len(args) and args[k] is not None:
                f = args[k]
                inst.places[id(storage)] = (f.block, f.off)
            else:
                inst.places.pop(id(storage), None)
        saved, stmt = self.inst, self.stmt
        self.inst = inst
        self.stack.append(inst)
        inst.active = True
        try:
            start = 0
            for s in program.sections:
                if s.declarative:
                    start = s.last + 1
            signal = self.run_range(start, len(program.paragraphs) - 1) if program.paragraphs else None
        finally:
            inst.active = False
            self.stack.pop()
            self.inst, self.stmt = saved, stmt
        if program.initial:
            for handle in inst.files.values():
                handle.shut(self)
        return STOP if signal == STOP else ""

    def run_range(self, first: int, last: int) -> Any:
        """Run paragraphs first..last. A GO TO out of the range goes on until
        control reaches the end of ``last`` again, as PERFORM does."""
        inst = self.inst
        inst.frames.append(last)
        depth = len(inst.frames)
        try:
            signal = self._run_range(inst, first, last, depth)
        finally:
            del inst.frames[depth - 1 :]
        if type(signal) is Unwind and signal.depth == depth:
            return None
        return signal

    def _run_range(self, inst: Instance, first: int, last: int, depth: int) -> Any:
        paragraphs = inst.program.paragraphs
        frames = inst.frames if self.dialect.unwind else None
        i, n = first, len(paragraphs)
        while i < n:
            if inst.segments:
                self._enter_segment(inst, i)
            signal = self.paragraph(paragraphs[i])
            if signal is not None:
                if type(signal) is int:
                    i = signal
                    continue
                if signal == EXIT_SECTION:
                    section = paragraphs[i].section
                    while i + 1 < n and paragraphs[i + 1].section == section and i != last:
                        i += 1
                elif signal != EXIT_PARAGRAPH:
                    return signal
            if i == last:
                return None
            if frames is not None and i in frames:
                return Unwind(max(k for k, end in enumerate(frames, 1) if end == i))
            i += 1
        return LEAVE

    def _enter_segment(self, inst: Instance, index: int) -> None:
        """Independent segments (50 and up) forget their ALTERs when control
        comes from another segment."""
        segment = inst.segments.get(index, 0)
        if segment != inst.segment and segment >= 50:
            for k in [k for k in inst.altered if inst.segments.get(k) == segment]:
                del inst.altered[k]
        inst.segment = segment

    def paragraph(self, p: Any) -> Any:
        for sentence in p.sentences:
            signal = self.block(sentence.body)
            if signal is not None and signal != NEXT:
                return signal
        return None

    def block(self, body: list[Stmt]) -> Any:
        execute = self._exec
        for s in body:
            self.steps += 1
            if self.steps > self.max_steps:
                raise StepLimit(f"{s.file}:{s.line}")
            self.stmt = s
            self.covered.add(s.id)
            signal = execute[s.verb](s)
            if signal is not None:
                return signal
        return None

    def branch(self, s: Stmt, way: Any) -> None:
        self.branches.add((s.id, way))
        if self.symbolic is not None:
            self.symbolic.branched(s, way)

    def outcome(self, s: Stmt, happened: bool) -> Any:
        """Run the ON / NOT ON phrase of a statement."""
        a = s.a
        if a["on"] is not None or a["not_on"] is not None:
            self.branch(s, "on" if happened else "not")
        body = a["on"] if happened else a["not_on"]
        return self.block(body) if body else None

    # ------------------------------------------------------------------
    # References
    # ------------------------------------------------------------------

    def resolve(self, ref: Ref) -> Any:
        found: Any = self.inst.layout.find(ref)
        if found is None:
            found = self.inst.layout.find_index(ref.name)
        if found is None and ref.name in self.registers:
            ref.item = ref.name  # looked up at each use: a tree outlives its machine
            return self.registers[ref.name]
        if found is None and ref.name == "LINAGE-COUNTER":
            names = [ref.quals[0]] if ref.quals else [f.name for f in self.inst.program.files.values() if f.linage]
            if names and names[0] in self.inst.linage:
                return self.inst.linage[names[0]]
        if found is None:
            raise Fault("name", f"{ref.name} is not defined", self.stmt)
        ref.item = found
        return found

    def place(self, item: Item) -> tuple[Block, int]:
        inst: Instance | None = self.inst
        storage = item.record.storage
        key = id(storage)
        while inst:
            got = inst.places.get(key)
            if got is not None:
                return got
            inst = inst.outer
        if item.record.root.entry.section == "LINKAGE":
            raise Fault("linkage", f"{item.label()} has no address (missing CALL argument)", self.stmt)
        raise Fault("name", f"no storage for {item.label()}", self.stmt)

    def index_field(self, index: IndexName) -> Field:
        inst: Instance | None = self.inst
        while inst:
            if inst.layout.indexes.get(index.name) is index:
                return inst.indexes[index.name]
            inst = inst.outer
        raise Fault("name", f"index {index.name}", self.stmt)

    def field(self, ref: Ref) -> Field:
        item = ref.item
        if item is None:
            item = self.resolve(ref)
        elif type(item) is str:
            item = self.registers[item]
        if type(item) is Field:
            return self._refmod(item, ref.refmod) if ref.refmod else item
        if type(item) is IndexName:
            return self.index_field(item)
        block, off = self.place(item)
        off += item.offset
        size = item.size
        subs = ref.subs
        if subs:
            dims = item.dims
            if len(subs) != len(dims):
                raise Fault("subscript", f"{ref.name} needs {len(dims)} subscripts, not {len(subs)}", self.stmt)
            for sub, dim in zip(subs, dims):
                if self.symbolic is None or type(sub) is Num:
                    k = self.integer(sub)
                else:
                    number = self.number(sub)
                    k = V.rescale(number, 0)
                    self.symbolic.index(ref.name, number, k, dim.maximum)
                if type(sub) is not Num and dim.maximum <= SMALL and self.stmt is not None:
                    self.uses.add((self.stmt.id, ref.name, k, dim.maximum))
                if k < 1 or k > dim.maximum:
                    at = off + (k - 1) * dim.stride
                    if at < 0 or at + size > len(block.data):
                        raise Fault("subscript", f"subscript of {ref.name} is {k}, outside 1..{dim.maximum}", self.stmt)
                    self.warn("subscript", f"subscript of {ref.name} is {k}, outside 1..{dim.maximum}")
                off += (k - 1) * dim.stride
        elif item.dims and not ref.refmod:
            pass  # a table used as a whole (SEARCH, functions with ALL)
        if item.odo is not None:
            size = self.current_size(item)
        f = Field(block, off, size, item.type, item)
        return self._refmod(f, ref.refmod) if ref.refmod else f

    def current_size(self, item: Item) -> int:
        """Size of a group that ends with an OCCURS DEPENDING table."""
        dim = item.odo
        assert dim is not None
        count = self.integer(dim.depending)
        count = max(dim.minimum, min(count, dim.maximum))
        return item.size - (dim.maximum - count) * dim.stride

    def full(self, f: Field) -> Field:
        """The field at its maximum length (receiving side)."""
        if f.item is not None and f.item.odo is not None and f.size != f.item.size:
            return Field(f.block, f.off, f.item.size, f.type, f.item)
        return f

    def _refmod(self, f: Field, refmod: tuple[Any, Any]) -> Field:
        start = self.integer(refmod[0])
        length = f.size - start + 1 if refmod[1] is None else self.integer(refmod[1])
        if length == 0 and 1 <= start <= f.size + 1:
            self.warn("refmod", f"reference modification of {f.item.label() if f.item else 'a function'} has length zero")
            return Field(f.block, f.off + start - 1, 0, TEXT, None)
        if start < 1 or length < 1 or start + length - 1 > f.size:
            name = f.item.label() if f.item else "function"
            at = f.off + start - 1
            message = f"reference modification ({start}:{length}) outside {name}, {f.size} bytes"
            if length < 1 or at < 0 or at + length > len(f.block.data):
                raise Fault("refmod", message, self.stmt)
            self.warn("refmod", message)
        whole = f.item.label() if f.item else f.label
        return Field(f.block, f.off + start - 1, length, TEXT, None, f"{whole}({start}:{length})" if whole else "")

    def warn(self, kind: str, message: str) -> None:
        if self.symbolic is not None:
            self.symbolic.finding(kind, message, self.stmt)

    # ------------------------------------------------------------------
    # Expressions
    # ------------------------------------------------------------------

    def value(self, e: Any) -> Any:
        """Field, Num, Str, Fig, or a (value, scale) pair."""
        t = type(e)
        if t is Ref:
            return self.field(e)
        if t is Num or t is Str or t is Fig or t is Field or isinstance(e, tuple):
            return e
        if t is Bin or t is Neg:
            return self.number(e)
        if t is LengthOf:
            return self.length_of(e.value), 0
        if t is Func:
            from .functions import call

            return call(self, e)
        if t is AddressOf:
            return self.address_of(e.value)
        raise NotModelled(f"expression {t.__name__}")

    def length_of(self, e: Any) -> int:
        if isinstance(e, Str):
            return len(e.value)
        if isinstance(e, Ref):
            item = e.item or self.resolve(e)
            if isinstance(item, Item) and not e.refmod and not e.subs:
                return self.current_size(item) if item.odo else item.size
        return self.value(e).size

    def address_of(self, ref: Ref) -> Any:
        raise NotModelled("ADDRESS OF")

    def number(self, e: Any) -> V.Number:
        t = type(e)
        if t is Num:
            return V.from_decimal(e.value)
        if t is Ref:
            return self.field_number(self.field(e))
        if isinstance(e, tuple):
            return e
        if t is Bin:
            left, right = self.number(e.left), self.number(e.right)
            op = e.op
            if op == "+":
                return self.ops.add(left, right)
            if op == "-":
                return self.ops.sub(left, right)
            if op == "*":
                return self.ops.mul(left, right)
            if op == "/":
                return self.ops.div(left, right)
            return self.ops.power(left, right)
        if t is Neg:
            return self.ops.sub((0, 0), self.number(e.value))
        if t is Field:
            return self.field_number(e)
        if t is Fig:
            if e.name == "ZERO":
                return 0, 0
            raise Fault("type", f"{e.name} used as a number", self.stmt)
        if t is Str:
            return V.text_number(e.value.encode("latin-1"))
        got = self.value(e)
        return got if isinstance(got, tuple) else self.number(got)

    def field_number(self, f: Field) -> V.Number:
        raw = bytes(f.block.data[f.off : f.off + f.size])
        number = V.read_number(raw, f.type)
        if not raw.isdigit() and not V.valid(raw, f.type):
            if self.comparing and f.type.usage == "DISPLAY":
                # Compilers do compare such fields, each in its own way.
                number = V.loose_number(raw, f.type)
                self.warn("data", f"{f.item.label() if f.item else 'a field'} is compared as a number but may hold none")
            else:
                self.undefined = True
        if self.uncut:
            whole = self.uncut.get((id(f.block), f.off))
            if whole is not None and whole[0] == raw:
                return whole[1]
        if self.symbolic is not None and f.block.shadow:
            return self.symbolic.read_number(f, number)
        return number

    def integer(self, e: Any) -> int:
        if type(e) is Num:
            return int(e.value)
        v, s = self.number(e)
        return v if s == 0 else V.rescale((v, s), 0)

    def text(self, v: Any, size: int = 0) -> bytes:
        """Bytes of an operand used as characters."""
        t = type(v)
        if t is Field:
            if v.type.kind in NUMERIC_KINDS:
                return self._digits(v)
            return v.raw()
        if t is Str:
            data = v.value.encode("latin-1")
            if v.all and size and data:
                data = (data * (size // len(data) + 1))[:size]
            return data
        if t is Fig:
            return bytes((self.fig_byte(v.name),)) * (size or 1)
        if t is Num:
            return v.text.lstrip("+-").replace(".", "").encode()
        if isinstance(v, tuple):
            return str(abs(V.rescale(v, 0))).encode()
        return self.text(self.value(v), size)

    def fig_byte(self, name: str) -> int:
        if name in ("HIGH-VALUE", "LOW-VALUE"):
            alphabet = self.inst.program.alphabets.get(self.inst.program.collating)
            if isinstance(alphabet, list):
                return alphabet[-1][0] if name == "HIGH-VALUE" else alphabet[0][0]
        return FIG_BYTE[name]

    def _digits(self, f: Field) -> bytes:
        """A number as text: its digits, without sign or point."""
        t = f.type
        raw = f.raw()
        if t.kind == NUM and t.usage == "DISPLAY":
            digits = V.display_digits(raw, t)[0]
            return digits + b"0" * -t.scale if t.scale < 0 else digits
        value, scale = V.read_number(raw, t)
        if scale < 0:
            value *= V.pow10(-scale)
        return str(abs(value)).rjust(t.digits if t.kind == NUM else 0, "0").encode()

    # ------------------------------------------------------------------
    # MOVE
    # ------------------------------------------------------------------

    def snapshot(self, f: Field) -> bytes:
        """Bytes of a field that remember where they came from."""
        if self.symbolic is not None and f.block.shadow:
            return self.symbolic.snapshot(f)
        return f.raw()

    def poke(self, block: Block, off: int, data: bytes, cells: Any = None) -> None:
        """The only way storage changes. ``cells`` says where the bytes come
        from, for the symbolic layer; None means they are plain constants."""
        block.data[off : off + len(data)] = data
        if self.uncut:
            for at in [k for k in self.uncut if k[0] == id(block) and off <= k[1] < off + len(data)]:
                del self.uncut[at]
        if self.symbolic is not None:
            self.symbolic.wrote(block, off, len(data))
            if block.shadow or cells:
                self.symbolic.write(block, off, len(data), cells)

    def put(self, f: Field, data: bytes, cells: Any = None) -> None:
        self.poke(f.block, f.off, data, cells)

    def move(self, source: Any, target: Field) -> None:
        data = self.converted(source, target)
        cells = self.symbolic.moved(source, target, data) if self.symbolic is not None else None
        self.poke(target.block, target.off, data, cells)

    def converted(self, source: Any, target: Field) -> bytes:
        """The bytes ``target`` holds after MOVE source TO target."""
        t, size = target.type, target.size
        kind = t.kind
        st = type(source)
        if st is Field:
            sk = source.type.kind
            if sk == GROUP or kind == GROUP:
                return justify(source.raw(), size, t.justified and kind != GROUP)
            if kind in (ALNUM, ALPHA):
                raw = self._digits(source) if sk in NUMERIC_KINDS else source.raw()
                return justify(raw, size, t.justified)
            if kind == AEDIT:
                return V.edit_text(self._digits(source) if sk in NUMERIC_KINDS else source.raw(), t)
            if sk in (ALNUM, ALPHA, AEDIT):
                if source.size == 0:
                    return default_bytes(t, size)
                number, negative = alphanumeric_number(source.raw(), t)
                return V.write_number(number, size, t, negative=negative)  # type: ignore[return-value]
            raw = source.raw()
            number = V.read_number(raw, source.type)
            broken = not raw.isdigit() and not V.valid(raw, source.type)
            negative = V.is_negative(raw, source.type) if number[0] == 0 or sk == NUM else number[0] < 0
            if kind == NUM and source.type.symbols == t.symbols and source.type.usage == t.usage == "DISPLAY" and size == source.size \
                    and source.type.sign_leading == t.sign_leading and source.type.sign_separate == t.sign_separate \
                    and source.type.signed == t.signed:
                if broken:
                    self.warn("data", f"{source.item.label() if source.item else 'a field'} is moved as a number but may hold none")
                return raw
            self.undefined |= broken
            return V.write_number(number, size, t, negative=negative)  # type: ignore[return-value]
        if st is Str:
            data = source.value.encode("latin-1")
            if source.all and data:
                if kind in NUMERIC_KINDS or kind == NEDIT:
                    digits = (data * (t.digits // len(data) + 1))[: t.digits]
                    return V.write_number((V.text_number(digits)[0], t.scale), size, t)  # type: ignore[return-value]
                return (data * (size // len(data) + 1))[:size]
            if kind in (GROUP, ALNUM, ALPHA):
                return justify(data, size, t.justified and kind != GROUP)
            if kind == AEDIT:
                return V.edit_text(data, t)
            if kind == NUM and t.usage == "DISPLAY" and len(data) == size and t.scale == 0 and not t.sign_separate:
                return data
            number, negative = alphanumeric_number(data, t)
            return V.write_number(number, size, t, negative=negative)  # type: ignore[return-value]
        if st is Fig:
            if kind in NUMERIC_KINDS or kind == NEDIT:
                if source.name == "ZERO":
                    return V.write_number((0, 0), size, t)  # type: ignore[return-value]
                if kind != NEDIT:
                    return bytes((self.fig_byte(source.name),)) * size
            if kind == AEDIT:
                return V.edit_text(bytes((self.fig_byte(source.name),)) * size, t)
            return bytes((self.fig_byte(source.name),)) * size
        if st is Num:
            if kind in (GROUP, ALNUM, ALPHA):
                return justify(source.text.lstrip("+-").replace(".", "").encode(), size, t.justified and kind != GROUP)
            if kind == AEDIT:
                return V.edit_text(source.text.lstrip("+-").encode(), t)
            return V.write_number(V.from_decimal(source.value), size, t)  # type: ignore[return-value]
        if isinstance(source, tuple):
            if kind in (GROUP, ALNUM, ALPHA):
                return justify(str(abs(V.rescale(source, 0))).encode(), size, t.justified and kind != GROUP)
            return V.write_number(source, size, t)  # type: ignore[return-value]
        return self.converted(self.value(source), target)

    def store(self, number: V.Number, target: Field, rounded: bool, keep: bool) -> bool:
        """Arithmetic result into a field. False on size error."""
        if target.type.kind not in (NUM, NEDIT, FLOAT, INDEX, POINTER):
            raise Fault("type", "arithmetic result into a non numeric field", self.stmt)
        data = V.write_number(number, target.size, target.type, rounded, keep)
        cells = self.symbolic.stored(number, target, rounded, keep, data) if self.symbolic is not None else None
        if data is None:
            return False
        if self.uncut is not None and target.type.kind == NUM and V.read_number(data, target.type)[0] == 0:
            data = V.write_number((0, 0), target.size, target.type) or data  # the sign of zero proves nothing
        self.poke(target.block, target.off, data, cells)
        if self.uncut is not None and target.type.kind == NUM and self.stmt.a.get("late"):
            whole = V.rescale(number, target.type.scale, rounded), target.type.scale
            if whole != V.read_number(data, target.type):
                self.uncut[id(target.block), target.off] = data, whole
        return True

    # ------------------------------------------------------------------
    # Conditions
    # ------------------------------------------------------------------

    def test(self, c: Any) -> bool:
        t = type(c)
        if t is Rel:
            return self.relation(c)
        if t is And:
            return self.test(c.left) and self.test(c.right)
        if t is Or:
            return self.test(c.left) or self.test(c.right)
        if t is Not:
            return not self.test(c.value)
        if t is CondName:
            return self.condition_name(c.ref)
        if t is IsClass:
            return self.class_test(c) != c.negated
        if t is IsSign:
            number = self.number(c.value)
            v = number[0]
            result = v > 0 if c.name == "POSITIVE" else v < 0 if c.name == "NEGATIVE" else v == 0
            if self.symbolic is not None:
                self.symbolic.sign(number, c.name, result)
            return result != c.negated
        if t is Truth:
            return c.value
        raise NotModelled(f"condition {t.__name__}")

    def relation(self, c: Rel) -> bool:
        try:
            left, right = self.value(c.left), self.value(c.right)
            order = self.compare(left, right)
        except V.DivideByZero:
            return False
        op = c.op
        result = (order == 0 if op == "=" else order != 0 if op == "<>" else order < 0 if op == "<" else order > 0 if op == ">"
                  else order <= 0 if op == "<=" else order >= 0)
        if self.symbolic is not None:
            self.symbolic.relation(c, left, right, result)
        return result

    def is_numeric(self, v: Any) -> bool:
        t = type(v)
        return t is Num or (t is Field and v.type.kind in NUMERIC_KINDS) or isinstance(v, tuple)

    def compare(self, a: Any, b: Any) -> int:
        an, bn = self.is_numeric(a), self.is_numeric(b)
        if (an or bn) and (an or _zero(a)) and (bn or _zero(b)):
            self.comparing = True
            try:
                return V.compare(self.number(a), self.number(b))
            finally:
                self.comparing = False
        x = self.text(a) if not _filling(a) else b""
        y = self.text(b) if not _filling(b) else b""
        if (_filling(a) and not y) or (_filling(b) and not x):
            return 0  # an empty text equals any figurative constant
        if _filling(a):
            x = self.text(a, len(y))
        if _filling(b):
            y = self.text(b, len(x))
        return self.collate(x, y)

    def collate(self, x: bytes, y: bytes, alphabet: str = "") -> int:
        if len(x) < len(y):
            x = x.ljust(len(y))
        elif len(y) < len(x):
            y = y.ljust(len(x))
        if x == y:
            return 0
        table = self.collating_table(alphabet)
        if table is not None:
            x, y = x.translate(table), y.translate(table)
        return (x > y) - (x < y)

    def collating_table(self, name: str = "") -> bytes | None:
        name = name or self.inst.program.collating
        if not name:
            return None
        alphabet = self.inst.program.alphabets.get(name)
        if isinstance(alphabet, list):
            table = bytearray(256)
            for rank, group in enumerate(alphabet):
                for c in group:
                    table[c] = min(rank, 255)
            return bytes(table)
        if alphabet == "EBCDIC":
            return bytes(bytes((c,)).decode("latin-1").encode("cp037", "replace")[0] for c in range(256))
        return None

    def condition_name(self, ref: Ref) -> bool:
        program: Program | None = self.inst.program
        while program:
            if ref.name in program.switches and not ref.quals:
                number, on = program.switches[ref.name]
                return self.switches[number] == on
            program = program.parent
        entry, parent = self.condition_entry(ref)
        subject = self.field(parent)
        for low, high in entry.values:
            if high is None:
                result = self.compare(subject, low) == 0
            else:
                result = self.compare(subject, low) >= 0 and self.compare(subject, high) <= 0
            if self.symbolic is not None:
                self.symbolic.condition(subject, low, high, result)
            if result:
                return True
        return False

    def condition_entry(self, ref: Ref) -> tuple[Any, Ref]:
        if ref.item is None:
            found = self.inst.layout.find_condition(ref)
            if found is None:
                raise Fault("name", f"condition {ref.name} is not defined", self.stmt)
            entry, item = found
            ref.item = (entry, Ref(item.name, (), ref.subs, None, ref.line, ref.file, item))
        return ref.item

    def class_test(self, c: IsClass) -> bool:
        f = self.value(c.value)
        raw = f.raw() if type(f) is Field else self.text(f)
        name = c.name
        if name == "NUMERIC":
            result = self._is_numeric_data(f, raw)
        elif name == "ALPHABETIC":
            result = all(65 <= b <= 90 or 97 <= b <= 122 or b == 32 for b in raw)
        elif name == "ALPHABETIC-LOWER":
            result = all(97 <= b <= 122 or b == 32 for b in raw)
        elif name == "ALPHABETIC-UPPER":
            result = all(65 <= b <= 90 or b == 32 for b in raw)
        else:
            allowed = self.class_bytes(name)
            result = all(b in allowed for b in raw)
        if self.symbolic is not None:
            self.symbolic.class_test(c, f, result)
        return result

    def class_bytes(self, name: str) -> frozenset[int]:
        allowed: set[int] = set()
        for low, high in self.inst.program.classes[name]:
            a, b = _ordinals(low), _ordinals(high)
            if low is high:
                allowed |= set(a)
            else:
                x, y = a[0], b[0]
                allowed |= set(range(min(x, y), max(x, y) + 1))
        return frozenset(allowed)

    @staticmethod
    def _is_numeric_data(f: Any, raw: bytes) -> bool:
        t = f.type if type(f) is Field else TEXT
        if t.kind == NUM and t.usage == "DISPLAY":
            if t.signed and t.sign_separate:
                mark = raw[0] if t.sign_leading else raw[-1]
                if mark not in (0x2B, 0x2D):
                    return False
            elif not t.signed:
                return raw.isdigit()
            return V.display_digits(raw, t)[0].isdigit()
        if t.kind == NUM and t.usage == "COMP-3":
            text = raw.hex()
            return text[:-1].isdigit() and (text[-1] in "cd" if t.signed else text[-1] == "f")
        if t.kind in NUMERIC_KINDS:
            return True
        return raw.isdigit()

    # ------------------------------------------------------------------
    # Statements: data movement and arithmetic
    # ------------------------------------------------------------------

    def x_move(self, s: Stmt) -> None:
        a = s.a
        if a["corr"]:
            for target in a["targets"]:
                for x, y in self.corresponding(a["value"], target):
                    self.move(self.field(x), self.field(y))
            return
        targets = a["targets"]
        source = self.value(a["value"])
        for k, ref in enumerate(targets):
            if k and type(a["value"]) is Ref and a["value"].subs:
                pass  # the sending subscript is evaluated once
            self.move(source, self.full(self.field(ref)))

    def corresponding(self, left: Ref, right: Ref, numeric: bool = False) -> list[tuple[Ref, Ref]]:
        a, b = left.item or self.resolve(left), right.item or self.resolve(right)
        out: list[tuple[Ref, Ref]] = []

        def walk(x: Item, y: Item) -> None:
            for child in x.children:
                e = child.entry
                if not e.name or e.redefines or e.occurs or child.type.kind == INDEX:
                    continue
                for other in y.children:
                    o = other.entry
                    if other.name != child.name or o.redefines or o.occurs:
                        continue
                    if child.type.kind == GROUP and other.type.kind == GROUP:
                        walk(child, other)
                    elif numeric and (child.type.kind != NUM or other.type.kind not in (NUM,)):
                        continue
                    else:
                        out.append((Ref(child.name, (), left.subs, None, left.line, left.file, child),
                                    Ref(other.name, (), right.subs, None, right.line, right.file, other)))
                    break

        walk(a, b)
        return out

    def _apply(self, s: Stmt, results: list[tuple[Field, bool, V.Number]], failed: bool = False) -> Any:
        """Store arithmetic results and run the SIZE ERROR phrases."""
        keep = s.a["on"] is not None or s.a["not_on"] is not None
        for target, rounded, number in results:
            if not self.store(number, target, rounded, keep):
                failed = True
        return self.outcome(s, failed)

    def _arithmetic(self, s: Stmt, compute: Callable[[], list[tuple[Field, bool, V.Number]]]) -> Any:
        try:
            results = compute()
        except V.DivideByZero:
            if self.symbolic is not None:
                self.symbolic.finding("divide" if s.a.get("on") is None else "handled", "division by zero", s)
            return self._apply(s, [], True)
        return self._apply(s, results)

    def _sum(self, items: list[Any]) -> V.Number:
        total: V.Number = (0, 0)
        for e in items:
            total = self.ops.add(total, self.number(e))
        return total

    def x_add(self, s: Stmt) -> Any:
        a = s.a
        if a["corr"]:
            target, rounded = a["to"][0]
            pairs = self.corresponding(a["from"][0], target, True)
            return self._arithmetic(s, lambda: [
                (self.field(y), rounded, self.ops.add(self.number(x), self.number(y))) for x, y in pairs])
        if a["giving"]:
            def compute() -> list[tuple[Field, bool, V.Number]]:
                total = self._sum([*a["from"], *(r for r, _ in a["to"] or [])])
                return [(self.field(r), rounded, total) for r, rounded in a["giving"]]
        else:
            def compute() -> list[tuple[Field, bool, V.Number]]:
                total = self._sum(a["from"])
                return self._each(s, a["to"], lambda f: self.ops.add(self.field_number(f), total))
        return self._arithmetic(s, compute)

    def _each(self, s: Stmt, targets: list[tuple[Any, bool]], f: Callable[[Field], V.Number]) -> list[tuple[Field, bool, V.Number]]:
        out = []
        for ref, rounded in targets:
            target = self.field(ref)
            number = f(target)
            out.append((target, rounded, number))
        return out

    def x_subtract(self, s: Stmt) -> Any:
        a = s.a
        if a["corr"]:
            target, rounded = a["to"][0]
            pairs = self.corresponding(a["from"][0], target, True)
            return self._arithmetic(s, lambda: [
                (self.field(y), rounded, self.ops.sub(self.number(y), self.number(x))) for x, y in pairs])

        def compute() -> list[tuple[Field, bool, V.Number]]:
            total = self._sum(a["from"])
            if a["giving"]:
                result = self.ops.sub(self.number(a["to"][0][0]), total)
                return [(self.field(r), rounded, result) for r, rounded in a["giving"]]
            return self._each(s, a["to"], lambda f: self.ops.sub(self.field_number(f), total))

        return self._arithmetic(s, compute)

    def x_multiply(self, s: Stmt) -> Any:
        a = s.a

        def compute() -> list[tuple[Field, bool, V.Number]]:
            left = self.number(a["left"])
            if a["giving"]:
                result = self.ops.mul(left, self.number(a["to"][0][0]))
                return [(self.field(r), rounded, result) for r, rounded in a["giving"]]
            return self._each(s, a["to"], lambda f: self.ops.mul(self.field_number(f), left))

        return self._arithmetic(s, compute)

    def x_divide(self, s: Stmt) -> Any:
        a = s.a

        def compute() -> list[tuple[Field, bool, V.Number]]:
            left = self.number(a["left"])
            if not a["giving"]:
                return self._each(s, a["to"], lambda f: self.ops.div(self.field_number(f), left))
            other = self.number(a["to"][0][0])
            dividend, divisor = (left, other) if a["mode"] == "BY" else (other, left)
            result = self.ops.div(dividend, divisor)
            out = [(self.field(r), rounded, result) for r, rounded in a["giving"]]
            if a["remainder"] is not None:
                target, rounded, _ = out[0]
                # The remainder uses the quotient cut to the size of the
                # receiving field, never rounded. Its own subscripts see the
                # quotient already stored.
                quotient = V.rescale(result, max(target.type.scale, 0)), max(target.type.scale, 0)
                before = target.raw()
                stored = self.store(result, target, rounded, a["on"] is not None or a["not_on"] is not None)
                out.append((self.field(a["remainder"]), False, self.ops.sub(dividend, self.ops.mul(quotient, divisor))))
                self.put(target, before)
                if not stored:
                    out.pop()
            return out

        return self._arithmetic(s, compute)

    def x_compute(self, s: Stmt) -> Any:
        a = s.a
        if self.symbolic is not None and self.dialect.name == "ibm":
            if "quotient" not in a:
                a["quotient"] = _uses_quotient(a["value"], False)
            if a["quotient"]:
                self.symbolic.finding("quotient", "a quotient goes into a further calculation; IBM compilers cut its decimals first, GnuCOBOL does not", s)

        def compute() -> list[tuple[Field, bool, V.Number]]:
            value = self.number(a["value"])
            return [(self.field(r), rounded, value) for r, rounded in a["to"]]

        return self._arithmetic(s, compute)

    def x_initialize(self, s: Stmt) -> None:
        a = s.a
        for ref in a["targets"]:
            target = self.field(ref)
            item = target.item
            if item is None or item.type.kind != GROUP:
                self._initialize_one(target, a["replacing"])
            else:
                self._initialize_group(item, target.block, target.off - item.offset, a["replacing"], True)

    def _initialize_group(self, item: Item, block: Block, base: int, replacing: list[Any], top: bool = False) -> None:
        for k in range(1 if top else item.entry.occurs or 1):
            at = base + k * item.size
            if item.type.kind == GROUP:
                for child in item.children:
                    if not child.entry.redefines:
                        self._initialize_group(child, block, at, replacing)
            elif item.name:
                self._initialize_one(Field(block, at + item.offset, item.size, item.type, item), replacing)

    def _initialize_one(self, target: Field, replacing: list[Any]) -> None:
        kind = target.type.kind
        if replacing:
            names = {NUM: "NUMERIC", FLOAT: "NUMERIC", ALNUM: "ALPHANUMERIC", GROUP: "ALPHANUMERIC", ALPHA: "ALPHABETIC",
                     AEDIT: "ALPHANUMERIC-EDITED", NEDIT: "NUMERIC-EDITED"}
            for name, value in replacing:
                if names.get(kind) == name:
                    self.move(self.value(value), target)
            return
        self.move(Fig("ZERO") if kind in NUMERIC_KINDS or kind == NEDIT else Fig("SPACE"), target)

    def x_set(self, s: Stmt) -> None:
        for kind, targets, value in s.a["actions"]:
            if kind == "cond":
                for ref in targets:
                    entry, parent = self.condition_entry(ref)
                    literal = entry.values[0][0] if value else entry.false_value
                    self.move(literal, self.field(parent))
            elif kind == "switch":
                for ref in targets:
                    number = self.inst.program.switch_names.get(ref.name)
                    if not number:
                        raise Fault("name", f"{ref.name} is not a switch", s)
                    self.switches[number] = value
            else:
                if any(isinstance(t, AddressOf) for t in targets) or isinstance(value, (AddressOf, Fig)):
                    self._set_address(targets, value)
                    continue
                source = self.value(value)
                number = self.number(source)
                for ref in targets:
                    target = self.field(ref)
                    if kind == "to":
                        self.store(number, target, False, False)
                    else:
                        change = V.add if kind == "up" else V.sub
                        self.store(change(self.field_number(target), number), target, False, False)

    def _set_address(self, targets: list[Any], value: Any) -> None:
        for t in targets:
            if isinstance(t, Ref) and isinstance(value, Fig):
                f = self.field(t)
                self.put(f, bytes(f.size))
            elif isinstance(t, Ref) and isinstance(value, AddressOf):
                f, source = self.field(t), self.field(value.value)
                known = next((k for k, x in self.addresses.items() if x == (source.block, source.off)), None)
                if known is None:
                    known = 0x100000 * (len(self.addresses) + 1)
                    self.addresses[known] = source.block, source.off
                self.put(f, known.to_bytes(f.size, "little"))
            elif isinstance(t, AddressOf) and isinstance(value, Ref) and int.from_bytes(self.field(value).raw(), "little") in self.addresses:
                item = t.value.item or self.resolve(t.value)
                self.inst.places[id(item.record.storage)] = self.addresses[int.from_bytes(self.field(value).raw(), "little")]
            elif isinstance(t, AddressOf) and isinstance(value, (AddressOf, Ref)):
                item = t.value.item or self.resolve(t.value)
                if isinstance(value, Ref):
                    raise NotModelled("SET ADDRESS OF ... TO pointer")
                source = self.field(value.value)
                self.inst.places[id(item.record.storage)] = (source.block, source.off)
            else:
                raise NotModelled("SET with addresses")

    # ------------------------------------------------------------------
    # Statements: control
    # ------------------------------------------------------------------

    def x_if(self, s: Stmt) -> Any:
        a = s.a
        result = self.test(a["cond"])
        self.branch(s, result)
        body = a["then"] if result else a["else"]
        return self.block(body) if body else None

    def x_evaluate(self, s: Stmt) -> Any:
        a = s.a
        subjects = a["subjects"]
        values = [None if isinstance(x, (Truth, CondName, Rel, IsClass, IsSign, Not, And, Or)) else self.value(x) for x in subjects]
        truths = [self.test(x) if v is None else None for x, v in zip(subjects, values)]
        for k, (_, rows, body) in enumerate(a["whens"]):
            for row in rows:
                if all(self._matches(o, v, t) for o, v, t in zip(row, values, truths)):
                    self.branch(s, k)
                    while not body and k + 1 < len(a["whens"]):
                        break
                    return self.block(body) if body else None
        self.branch(s, "other")
        return self.block(a["other"]) if a["other"] else None

    def _matches(self, o: Any, value: Any, truth: bool | None) -> bool:
        if o[0] == "any":
            return True
        if o[0] == "cond":
            return self.test(o[1]) == truth
        _, negated, low, high = o
        if high is None:
            result = self.relation(Rel("=", value, low))
        else:
            result = self.relation(Rel(">=", value, low)) and self.relation(Rel("<=", value, high))
        return result != negated

    def x_continue(self, s: Stmt) -> None:
        return None

    x_enter = x_continue
    x_entry = x_continue
    x_commit = x_continue
    x_rollback = x_continue
    x_unlock = x_continue

    def x_next(self, s: Stmt) -> Any:
        return NEXT

    def x_exit(self, s: Stmt) -> Any:
        what = s.a["what"]
        if what == "PROGRAM":
            return LEAVE if len(self.stack) > 1 or self.inst.program.using else None
        if what == "PERFORM":
            return CYCLE if s.a["cycle"] else EXIT_PERFORM
        if what == "PARAGRAPH":
            return EXIT_PARAGRAPH
        if what == "SECTION":
            return EXIT_SECTION
        return None

    def x_goback(self, s: Stmt) -> Any:
        return LEAVE if len(self.stack) > 1 else STOP

    def x_stop(self, s: Stmt) -> Any:
        if s.a["run"]:
            if s.a["code"] is not None:
                self.store(self.number(s.a["code"]), self.registers["RETURN-CODE"], False, False)
            return STOP
        self.output(self.text(s.a["literal"]), True)
        return None

    def range_of(self, ref: ProcRef, thru: ProcRef | None = None) -> tuple[int, int]:
        inst = self.inst
        got = inst.ranges.get(id(ref))
        if got is None:
            first = self._label(ref)
            got = (first[0], self._label(thru)[1]) if thru else first
            inst.ranges[id(ref)] = got
        return got

    def _label(self, ref: ProcRef) -> tuple[int, int]:
        labels = self.inst.labels
        got = labels.get((ref.name, ref.section))
        if got is None or not ref.section:
            here = self._section_of(self.stmt)
            got = labels.get((ref.name, here)) or got if not ref.section else got
        if got is None:
            got = labels.get((ref.name, ""))
        if got is None:
            raise Fault("name", f"paragraph {ref.name} is not defined", self.stmt)
        return got

    def _section_of(self, stmt: Stmt | None) -> str:
        if stmt is None:
            return ""
        table = self.inst.program.layouts.get("sections")
        if table is None:
            table = {}
            for p in self.inst.program.paragraphs:
                for sentence in p.sentences:
                    for x in all_statements(sentence.body):
                        table[x.id] = p.section
            self.inst.program.layouts["sections"] = table
        return table.get(stmt.id, "")

    def x_go(self, s: Stmt) -> Any:
        a = s.a
        if a["depending"] is not None:
            k = self.integer(a["depending"])
            targets = a["targets"]
            inside = 1 <= k <= len(targets)
            self.branch(s, k if inside else 0)
            if self.symbolic is not None:
                self.symbolic.choice(a["depending"], k, len(targets))
            return self.range_of(targets[k - 1])[0] if inside else None
        paragraph = self._paragraph_of(s)
        if paragraph in self.inst.altered:
            return self.inst.altered[paragraph]
        if not a["targets"]:
            raise Fault("goto", "GO TO without a target was never altered", s)
        return self.range_of(a["targets"][0])[0]

    def _paragraph_of(self, s: Stmt) -> int:
        if not self.inst.altered:
            return -1
        for p in self.inst.program.paragraphs:
            if p.sentences and p.sentences[0].body and p.sentences[0].body[0] is s:
                return p.index
        return -1

    def x_alter(self, s: Stmt) -> None:
        for source, target in s.a["pairs"]:
            self.inst.altered[self.range_of(source)[0]] = self.range_of(target)[0]

    def x_perform(self, s: Stmt) -> Any:
        a = s.a
        if a["body"] is not None:
            body = a["body"]

            def once() -> Any:
                signal = self.block(body)
                self.stmt = s
                return signal
        else:
            first, last = self.range_of(a["target"], a["thru"])

            def once() -> Any:
                signal = self.run_range(first, last)
                self.stmt = s
                return signal

        if a["times"] is not None:
            count = self.integer(a["times"])
            self.branch(s, count > 0)
            if self.symbolic is not None:
                self.symbolic.times(a["times"], count)
            for _ in range(count):
                signal = once()
                if signal is not None:
                    if signal == EXIT_PERFORM and a["body"] is not None:
                        break
                    if signal == CYCLE and a["body"] is not None:
                        continue
                    return signal
            return None
        if a["varying"]:
            signal = self._varying(s, a["varying"], 0, once, a)
            return None if signal == EXIT_PERFORM and a["body"] is not None else signal
        if a["until"] is not None or a["forever"]:
            return self._until(s, a, once)
        signal = once()
        if signal in (EXIT_PERFORM, CYCLE) and a["body"] is not None:
            return None
        return signal

    def _check(self, s: Stmt, condition: Any, level: int = 0) -> bool:
        self.steps += 1
        if self.steps > self.max_steps:
            raise StepLimit(f"{s.file}:{s.line}")
        self.stmt = s
        done = self.test(condition)
        self.branch(s, (level, done))
        return done

    def _until(self, s: Stmt, a: dict[str, Any], once: Callable[[], Any]) -> Any:
        inline = a["body"] is not None
        while True:
            if not a["forever"] and not a["test_after"] and self._check(s, a["until"]):
                return None
            signal = once()
            if signal is not None and not (inline and signal == CYCLE):
                return None if inline and signal == EXIT_PERFORM else signal
            if a["forever"]:
                self.steps += 1
                if self.steps > self.max_steps:
                    raise StepLimit(f"{s.file}:{s.line}")
            elif a["test_after"] and self._check(s, a["until"]):
                return None

    def _varying(self, s: Stmt, levels: list[Any], k: int, once: Callable[[], Any], a: dict[str, Any]) -> Any:
        ref, start, step, until = levels[k]
        inline = a["body"] is not None
        if k == 0:
            for r, first, _, _ in levels:
                self.move(self.value(first), self.field(r))
        after = a["test_after"]
        while True:
            if not after and self._check(s, until, k):
                return None
            if k + 1 < len(levels):
                signal = self._varying(s, levels, k + 1, once, a)
            else:
                signal = once()
                if inline and signal == CYCLE:
                    signal = None
            if signal is not None:
                return signal
            if after and self._check(s, until, k):
                return None
            target = self.field(ref)
            self.store(self.ops.add(self.field_number(target), self.number(step)), target, False, False)
            if k + 1 < len(levels):
                inner = levels[k + 1]
                self.move(self.value(inner[1]), self.field(inner[0]))

    def x_call(self, s: Stmt) -> Any:
        a = s.a
        target = self.value(a["program"])
        name = self.text(target).decode("latin-1").strip().upper()
        args: list[Any] = []
        for mode, e in a["using"]:
            if e is None:
                args.append(None)
                continue
            f = self.value(e)
            if type(f) is not Field:
                if type(f) is Str:
                    f = temp(f.value.encode("latin-1"))
                elif type(f) is Num:
                    f = temp(V.write_number(V.from_decimal(f.value), 4, INTEGER), INTEGER)  # type: ignore[arg-type]
                elif type(f) is Fig:
                    f = temp(self.text(f, 1))
                else:
                    f = temp(V.write_number(f, 4, INTEGER), INTEGER)  # type: ignore[arg-type]
            elif mode != "REFERENCE":
                f = Field(copy_block(f), 0, f.size, f.type, None)
            args.append(f)
        program = self.lookup(name)
        if program is not None:
            self.put(self.registers["RETURN-CODE"], bytes(4))
            signal = self.call_program(program, args)
            self.stmt = s
            if signal == STOP:
                return STOP
        elif name in self.hooks:
            self.hooks[name](self, args)
            self.put(self.registers["RETURN-CODE"], bytes(4))
        else:
            if a["on"] is None:
                raise Fault("call", f"program {name} not found", s)
            return self.outcome(s, True)
        if a["returning"] is not None:
            self.move(self.registers["RETURN-CODE"], self.field(a["returning"]))
        return self.outcome(s, False)

    def lookup(self, name: str) -> Program | None:
        here: Program | None = self.inst.program
        for child in here.nested:  # type: ignore[union-attr]
            if child.name == name:
                return child
        while here is not None and here.parent is not None:
            for sibling in here.parent.nested:
                if sibling.name == name and sibling.common and sibling is not here:
                    return sibling
            here = here.parent
        found = self.library.get(name)
        return found[0] if found else None

    def x_cancel(self, s: Stmt) -> None:
        for e in s.a["programs"]:
            name = self.text(self.value(e)).decode("latin-1").strip().upper()
            program = self.lookup(name)
            if program is not None:
                self._cancel(program)

    def _cancel(self, program: Program) -> None:
        inst = self.instances.get(id(program))
        if inst is not None and not inst.active:
            for handle in inst.files.values():
                handle.shut(self)
            inst.fresh = True
        for child in program.nested:
            self._cancel(child)

    # ------------------------------------------------------------------
    # Statements: terminal
    # ------------------------------------------------------------------

    def output(self, data: bytes, newline: bool) -> None:
        self._line += data
        if newline:
            self.stdout.append(self._line)
            self._line = b""

    def x_display(self, s: Stmt) -> None:
        out = []
        for e in s.a["items"]:
            v = self.value(e)
            if type(v) is Field:
                if self.symbolic is not None:
                    self.symbolic.printed.append(self.snapshot(v))
                out.append(V.shown(v.raw(), v.type, self.dialect.pretty))
            elif type(v) is Num:
                out.append((v.text if self.dialect.pretty else v.text.replace(".", "")).lstrip("+").encode())
            elif isinstance(v, tuple):
                out.append(shown_number(v))
            else:
                out.append(self.text(v, 1))
        self.output(b"".join(out), s.a["advancing"])

    def x_accept(self, s: Stmt) -> Any:
        a = s.a
        target = self.field(a["target"])
        source = a["source"]
        device = self.inst.program.mnemonics.get(source, source)
        if source in ("DATE", "DAY", "TIME", "DAY-OF-WEEK", "DATE YYYYMMDD", "DAY YYYYDDD"):
            data = self.now(source)
            self.move(temp(data.encode(), Type(NUM, "DISPLAY", digits=len(data), symbols="9" * len(data))), target)
        elif device in ("", "SYSIN", "SYSIPT", "CONSOLE", "SYSCONS"):
            line = self.stdin.pop(0) if self.stdin else b""
            if self.symbolic is not None:
                self.symbolic.accepted(target, line)
            raw = target.type.kind == NUM and target.type.usage == "DISPLAY" and len(line) >= target.size
            source = temp(line)
            source.block.shadow = getattr(line, "cells", None)
            self.move(source, Field(target.block, target.off, target.size, TEXT) if raw else target)
        else:
            raise NotModelled(f"ACCEPT FROM {source}")
        return self.outcome(s, False)

    def now(self, what: str) -> str:
        if what in self.clock:
            return self.clock[what]
        return {"DATE": "261224", "DATE YYYYMMDD": "20261224", "DAY": "26358", "DAY YYYYDDD": "2026358", "TIME": "10301500",
                "DAY-OF-WEEK": "4"}[what]

    def x_exec(self, s: Stmt) -> Any:
        if self.exec_hook is None:
            raise NotModelled(f"EXEC {s.a['kind']}")
        return self.exec_hook(self, s)

    # ------------------------------------------------------------------
    # Statements: strings
    # ------------------------------------------------------------------

    def _set_number(self, ref: Any, value: int) -> None:
        self.store((value, 0), self.field(ref), False, False)

    def x_string(self, s: Stmt) -> Any:
        a = s.a
        target = self.field(a["into"])
        at = self.integer(a["pointer"]) - 1 if a["pointer"] is not None else 0
        overflow = at < 0 or at >= target.size
        if not overflow:
            for e, by in a["sources"]:
                source = self.value(e)
                data = source.raw() if type(source) is Field and source.type.usage == "DISPLAY" else self.text(source, 1)
                if by != "SIZE":
                    delimiter = self.text(self.value(by), 1)
                    k = data.find(delimiter) if delimiter else -1
                    if k >= 0:
                        data = data[:k]
                room = target.size - at
                piece = data[:room]
                cells = self.symbolic.piece(source, 0, len(piece)) if self.symbolic is not None else None
                self.poke(target.block, target.off + at, piece, cells)
                at += len(piece)
                if len(data) > room:
                    overflow = True
                    break
            if a["pointer"] is not None:
                self._set_number(a["pointer"], at + 1)
        return self.outcome(s, overflow)

    def x_unstring(self, s: Stmt) -> Any:
        a = s.a
        origin = self.value(a["source"])
        source = self.text(origin)
        at = self.integer(a["pointer"]) - 1 if a["pointer"] is not None else 0
        overflow = at < 0 or at >= len(source)
        filled = 0
        if not overflow:
            delimiters = [(self.text(self.value(d), 1), every) for d, every in a["delimiters"]]
            for ref, delimiter_in, count_in in a["into"]:
                if at >= len(source):
                    break
                target = self.field(ref)
                found = b""
                start = at
                if not delimiters:
                    size = target.size - (1 if target.type.sign_separate else 0)
                    piece = source[at : at + size]
                    at += len(piece)
                else:
                    end = len(source)
                    after = len(source) + 0
                    best = None
                    for k in range(at, len(source)):
                        for d, every in delimiters:
                            if source.startswith(d, k):
                                best = (k, d, every)
                                break
                        if best:
                            break
                    if best:
                        end, found, every = best
                        after = end + len(found)
                        if every:
                            while source.startswith(found, after):
                                after += len(found)
                    piece = source[at:end]
                    at = after
                part = temp(piece)
                if self.symbolic is not None:
                    part.block.shadow = self.symbolic.piece(origin, start, len(piece))
                self.move(part, target)
                if delimiter_in is not None:
                    self.move(temp(found) if found else Fig("SPACE"), self.field(delimiter_in))
                if count_in is not None:
                    self._set_number(count_in, len(piece))
                filled += 1
            if at < len(source):
                overflow = True
            if a["pointer"] is not None:
                self._set_number(a["pointer"], at + 1)
            if a["tallying"] is not None:
                self._set_number(a["tallying"], self.integer(a["tallying"]) + filled)
        return self.outcome(s, overflow)

    def x_inspect(self, s: Stmt) -> None:
        a = s.a
        target = self.value(a["target"])
        numeric = type(target) is Field and target.type.kind == NUM and target.type.usage == "DISPLAY"
        if numeric:
            data = bytearray(V.display_digits(target.raw(), target.type)[0])
        else:
            data = bytearray(target.raw() if type(target) is Field else self.text(target))
        if a["tallying"]:
            self._tally(a["tallying"], bytes(data), target)
        changed = bytearray(data)
        if a["replacing"]:
            self._replace(a["replacing"], changed)
        if a["converting"]:
            old, new, limits = a["converting"]
            x = self.text(self.value(old), 1)
            y = self.text(self.value(new), len(x))
            table = {}
            for p, q in zip(x, y):
                table.setdefault(p, q)
            low, high = self._limits(bytes(changed), limits)
            for k in range(low, high):
                changed[k] = table.get(changed[k], changed[k])
        if changed != data or (self.symbolic is not None and (a["replacing"] or a["converting"])):
            if numeric:
                raw = target.raw()
                negative = V.is_negative(raw, target.type)
                if target.type.signed:
                    value = V._digits_value(bytes(changed))
                    changed = bytearray(V.write_display(value, negative, target.size, target.type))
            cells = None
            if self.symbolic is not None and type(target) is Field:
                rules = [(kind, self.text(self.value(what), 1) if what is not None else b"", self.text(self.value(by), 1), not limits)
                         for kind, what, by, limits in a["replacing"]]
                if a["converting"]:
                    rules += [("ALL", bytes((p,)), bytes((q,)), not limits) for p, q in table.items()]
                cells = self.symbolic.replaced(target, rules, target.raw(), bytes(changed))
            self.put(target, bytes(changed), cells)

    def _limits(self, data: bytes, clauses: list[tuple[str, Any]]) -> tuple[int, int]:
        low, high = 0, len(data)
        for kind, e in clauses:
            if kind == "AFTER":
                mark = self.text(self.value(e), 1)
                k = data.find(mark)
                low = k + len(mark) if k >= 0 else len(data)
        for kind, e in clauses:
            if kind == "BEFORE":
                mark = self.text(self.value(e), 1)
                k = data.find(mark, low if any(c == "AFTER" for c, _ in clauses) else 0)
                high = k if k >= 0 else high
        return low, max(low, high)

    def _tally(self, groups: list[Any], data: bytes, target: Any = None) -> None:
        rules = []
        for counter, clauses in groups:
            for kind, what, limits in clauses:
                low, high = self._limits(data, limits)
                text = b"" if what is None else self.text(self.value(what), 1)
                rules.append([counter, kind, text, low, high, True, 0])
        k = 0
        while k < len(data):
            step = 1
            for rule in rules:
                _, kind, text, low, high, alive, _ = rule
                if k < low or k >= high:
                    continue
                if kind == "CHARACTERS":
                    rule[6] += 1
                    break
                match = k + len(text) <= high and data.startswith(text, k)
                if kind == "LEADING":
                    if not alive:
                        continue
                    if not match:
                        rule[5] = False
                        continue
                elif kind == "TRAILING":
                    tail = data[k:high]
                    match = len(text) > 0 and len(tail) % len(text) == 0 and tail == text * (len(tail) // len(text))
                if match:
                    rule[6] += 1
                    step = len(text)
                    break
            k += step
        counts: list[Any] = [(count, 0) for *_, count in rules]
        if self.symbolic is not None and type(target) is Field:
            counts = self.symbolic.counted(target, [r[1:5] for r in rules], counts)
        for (counter, *_), count in zip(rules, counts):
            if count[0] or type(count) is not tuple:
                f = self.field(counter)
                self.store(self.ops.add(self.field_number(f), count), f, False, False)

    def _replace(self, clauses: list[Any], data: bytearray) -> None:
        original = bytes(data)
        rules = []
        for kind, what, by, limits in clauses:
            low, high = self._limits(original, limits)
            text = b"" if what is None else self.text(self.value(what), 1)
            new = self.text(self.value(by), len(text) or 1)
            if what is not None and len(new) != len(text):
                new = (new * len(text))[: len(text)] if len(new) == 1 else new[: len(text)].ljust(len(text))
            rules.append([kind, text, new, low, high, True])
        k = 0
        while k < len(original):
            step = 1
            for rule in rules:
                kind, text, new, low, high, alive = rule
                if k < low or k >= high or not alive:
                    continue
                if kind == "CHARACTERS":
                    data[k] = new[0]
                    break
                match = k + len(text) <= high and original.startswith(text, k)
                if kind == "LEADING" and not match:
                    rule[5] = False
                    continue
                if kind == "TRAILING":
                    tail = original[k:high]
                    match = len(tail) % len(text) == 0 and tail == text * (len(tail) // len(text))
                if match:
                    data[k : k + len(text)] = new
                    if kind == "FIRST":
                        rule[5] = False
                    step = len(text)
                    break
            k += step

    # ------------------------------------------------------------------
    # Statements: SEARCH
    # ------------------------------------------------------------------

    def x_search(self, s: Stmt) -> Any:
        a = s.a
        ref = a["table"]
        item = ref.item or self.resolve(ref)
        e = item.entry
        size = e.occurs
        if e.depending is not None:
            size = min(size, max(self.integer(e.depending), 0))
        first = self.index_field(self.inst.layout.find_index(e.indexes[0])) if e.indexes else None  # type: ignore[arg-type]
        index, also = first, None
        if a["varying"] is not None:
            also = self.field(a["varying"])
            if a["varying"].name in e.indexes:
                index, also = also, None
        if index is None:
            raise Fault("search", f"{ref.name} has no index", s)
        if a["all"]:
            return self._search_all(s, item, index, size)
        while True:
            self.steps += 1
            if self.steps > self.max_steps:
                raise StepLimit(f"{s.file}:{s.line}")
            k = self.field_number(index)[0]
            if k < 1 or k > size:
                self.turn = 0
                self.branch(s, "end")
                return self.block(a["on"]) if a["on"] else None
            self.turn = min(k, SMALL)
            for n, (_, condition, body) in enumerate(a["whens"]):
                if self.test(condition):
                    self.turn = 0
                    if size <= SMALL:
                        self.uses.add((s.id, ref.name, k, size))
                    self.branch(s, n)
                    return self.block(body) if body else None
            self.store((k + 1, 0), index, False, False)
            if also is not None:
                self.store(self.ops.add(self.field_number(also), (1, 0)), also, False, False)

    def _search_all(self, s: Stmt, item: Item, index: Field, size: int) -> Any:
        """Binary search; the result is the one a linear scan gives when the
        table is ordered, which the standard requires."""
        a = s.a
        _, condition, body = a["whens"][0]
        terms: list[Rel] = []

        def flatten(c: Any) -> None:
            if isinstance(c, And):
                flatten(c.left)
                flatten(c.right)
            else:
                terms.append(c)

        flatten(condition)
        low, high = 0, size + 1
        keys = {key.name: ascending for ascending, key in item.entry.keys}
        while low + 1 < high:
            middle = (low + high) // 2
            self.store((middle, 0), index, False, False)
            self.turn = min(middle, SMALL)
            order = 0
            for term in terms:
                if isinstance(term, CondName):
                    entry, parent = self.condition_entry(term.ref)
                    subject = self.field(parent)
                    order = self.compare(subject, entry.values[0][0])
                    name = parent.name
                    if self.symbolic is not None:
                        self.symbolic.condition(subject, entry.values[0][0], None, order == 0)
                else:
                    left, right = self.value(term.left), self.value(term.right)
                    name = term.left.name if isinstance(term.left, Ref) else ""
                    if name not in keys and isinstance(term.right, Ref) and term.right.name in keys:
                        left, right, name = right, left, term.right.name
                    order = self.compare(left, right)
                    if self.symbolic is not None:
                        self.symbolic.relation(Rel("=", left, right), left, right, order == 0)
                if order:
                    if not keys.get(name, True):
                        order = -order
                    break
            self.turn = 0
            if order == 0:
                if size <= SMALL:
                    self.uses.add((s.id, a["table"].name, middle, size))
                self.branch(s, 0)
                return self.block(body) if body else None
            if order < 0:
                low = middle
            else:
                high = middle
        self.branch(s, "end")
        return self.block(a["on"]) if a["on"] else None

    # ------------------------------------------------------------------
    # Files (see files.py)
    # ------------------------------------------------------------------

    def handle(self, name: str) -> Any:
        inst: Instance | None = self.inst
        while inst:
            if name in inst.files:
                handle = inst.files[name]
                handle.entry = inst.program.files[name]  # an EXTERNAL file has one entry per program
                return handle
            inst = inst.outer
        raise Fault("name", f"file {name} is not defined", self.stmt)

    def file_of_record(self, ref: Ref) -> str:
        item = ref.item or self.resolve(ref)
        name = item.record.file
        if not name:
            for r in item.record.storage.records:
                if r.file:
                    return r.file
            raise Fault("name", f"{ref.name} is not a file record", self.stmt)
        return name

    def file_done(self, s: Stmt, handle: Any, status: str, kind: str) -> Any:
        """Set the FILE STATUS and choose AT END, INVALID KEY or USE."""
        self.set_status(handle, status)
        a = s.a
        if status[0] == "0":
            return self.outcome(s, False) if "on" in a else None
        matching = {"END": "1", "INVALID": "2", "EOP": ""}.get(a.get("on_kind", ""), "")
        if a.get("on") is not None and matching and status[0] == matching:
            return self.outcome(s, True)
        if a.get("on") is not None or a.get("not_on") is not None:
            self.branch(s, "error")
        used, signal = self.declarative(handle)
        if signal is not None:
            return signal
        if not used and handle.entry.status is None:
            if status[0] in "12" and "on" in a and a["on_kind"]:
                return None
            raise Fault("file", f"file error {status} on {handle.entry.name}", s)
        return None

    def set_status(self, handle: Any, status: str) -> None:
        handle.status = status
        if handle.entry.status is not None:
            cells = self.symbolic.status_cells(handle, status) if self.symbolic is not None else None
            self.put(self.field(handle.entry.status), status.encode(), cells)

    def declarative(self, handle: Any) -> tuple[bool, Any]:
        here = inst = self.inst
        while inst is not None:
            for wanted in (handle.entry.name, handle.mode or handle.wanted):
                for section in inst.program.sections:
                    use = section.use
                    if use and wanted and wanted in use.get("files", ()) and (inst is here or use["global"]):
                        saved = self.stmt
                        self.inst = inst
                        try:
                            signal = self.run_range(section.first, section.last)
                        finally:
                            self.inst, self.stmt = here, saved
                        return True, signal
            inst = inst.outer
        return False, None

    def x_open(self, s: Stmt) -> Any:
        for mode, name in s.a["files"]:
            handle = self.handle(name)
            signal = self.file_done(s, handle, handle.open(self, mode), "")
            if signal is not None:
                return signal
        return None

    def x_close(self, s: Stmt) -> Any:
        for name, option in s.a["files"]:
            handle = self.handle(name)
            signal = self.file_done(s, handle, handle.close(self, option), "")
            if signal is not None:
                return signal
        return None

    def x_read(self, s: Stmt) -> Any:
        a = s.a
        handle = self.handle(a["file"])
        status = handle.read(self, a["direction"], a["key"], a["on_kind"] == "INVALID")
        if status[0] == "0" and a["into"] is not None:
            self.move(self.record_field(handle), self.full(self.field(a["into"])))
        return self.file_done(s, handle, status, "END")

    def fit(self, handle: Any, sizes: tuple[int, int]) -> Field:
        """The record just read, at a size the sort file accepts."""
        block, off = handle.area(self)
        size = min(max(handle.last_size, sizes[0]), sizes[1])
        if handle.last_size < size:
            self.poke(block, off + handle.last_size, b" " * (min(size, len(block.data) - off) - handle.last_size))
        return Field(block, off, size, TEXT)

    def record_field(self, handle: Any) -> Field:
        """The record area as last read, for INTO."""
        block, off = handle.area(self)
        t = Type(GROUP)
        records = handle.entry.records
        if len(records) == 1 and not records[0].children:
            item = next(r.root for r in self.inst.layout.records if r.root.entry is records[0])
            t = item.type
        return Field(block, off, handle.last_size, t)

    def x_write(self, s: Stmt) -> Any:
        a = s.a
        handle = self.handle(self.file_of_record(a["record"]))
        record = self.field(a["record"])
        if a["from"] is not None:
            self.move(self.value(a["from"]), self.full(record))
            record = self.field(a["record"])
        status, end_of_page = handle.write(self, record, a["advancing"])
        if a["on_kind"] == "EOP" and status[0] == "0":
            self.set_status(handle, status)
            return self.outcome(s, end_of_page)
        return self.file_done(s, handle, status, "INVALID")

    def x_rewrite(self, s: Stmt) -> Any:
        a = s.a
        handle = self.handle(self.file_of_record(a["record"]))
        record = self.field(a["record"])
        if a["from"] is not None:
            self.move(self.value(a["from"]), self.full(record))
            record = self.field(a["record"])
        return self.file_done(s, handle, handle.rewrite(self, record), "INVALID")

    def x_delete(self, s: Stmt) -> Any:
        handle = self.handle(s.a["file"])
        return self.file_done(s, handle, handle.delete(self), "INVALID")

    def x_start(self, s: Stmt) -> Any:
        a = s.a
        handle = self.handle(a["file"])
        return self.file_done(s, handle, handle.start(self, a["op"], a["key"]), "INVALID")

    def x_sort(self, s: Stmt) -> Any:
        from .files import sort_statement

        return sort_statement(self, s)

    x_merge = x_sort

    def x_release(self, s: Stmt) -> None:
        a = s.a
        record = self.field(a["record"])
        if a["from"] is not None:
            self.move(self.value(a["from"]), record)
        self.sort_runs[self.file_of_record(a["record"])].append(self.snapshot(self.field(a["record"])))

    def x_return(self, s: Stmt) -> Any:
        a = s.a
        run = self.sort_runs[a["file"]]
        if not run:
            return self.outcome(s, True)
        data = run.pop(0)
        handle = self.handle(a["file"])
        block, off = handle.area(self)
        self.poke(block, off, data, getattr(data, "cells", None))
        handle.last_size = len(data)
        if a["into"] is not None:
            self.move(self.record_field(handle), self.full(self.field(a["into"])))
        return self.outcome(s, False)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _uses_quotient(e: Any, inside: bool) -> bool:
    if isinstance(e, Bin):
        return e.op == "/" and inside or _uses_quotient(e.left, True) or _uses_quotient(e.right, True)
    return isinstance(e, Neg) and _uses_quotient(e.value, inside)


def all_statements(body: list[Stmt]) -> Any:
    """Every statement of a block, nested ones included."""
    for s in body:
        yield s
        for inner in sub_blocks(s):
            yield from all_statements(inner)


def sub_blocks(s: Stmt) -> list[list[Stmt]]:
    a = s.a
    out = [a[k] for k in ("then", "else", "body", "on", "not_on", "other") if isinstance(a.get(k), list)]
    if s.verb == "EVALUATE" or s.verb == "SEARCH":
        out += [body for _, _, body in a["whens"]]
    return out


def copy_block(f: Field) -> Block:
    block = Block(0, f.block.name)
    block.data = bytearray(f.raw())
    return block


def default_bytes(t: Type, size: int) -> bytes:
    """Contents of an item without VALUE: zero for numbers, else spaces, both
    edited where the picture says so."""
    if t.kind in NUMERIC_KINDS:
        return V.write_number((0, 0), size, t) or bytes(size)
    if t.kind == NEDIT:
        return V.edit(0, False, t)
    return V.edit_text(b"", t) if t.kind == AEDIT else b" " * size


def justify(data: bytes, size: int, right: bool) -> bytes:
    if right:
        return data[-size:] if len(data) >= size else data.rjust(size)
    return data[:size].ljust(size)


def alphanumeric_number(raw: bytes, t: Type) -> tuple[V.Number, bool]:
    """MOVE of characters to a number, as libcob converts them: spaces and
    separators are skipped, anything else makes the result zero."""
    text = raw.strip()
    negative = False
    if text[:1] in (b"+", b"-"):
        negative = text[:1] == b"-"
        text = text[1:]
    point, separator = (0x2C, 0x2E) if t.comma else (0x2E, 0x2C)
    value = scale = 0
    seen = False
    for c in text:
        if 0x30 <= c <= 0x39:
            value = value * 10 + c - 0x30
            scale += seen
        elif c == point and not seen:
            seen = True
        elif c not in (0x20, separator):
            return (0, 0), False
    return ((-value if negative else value), scale), negative


def shown_number(v: V.Number) -> bytes:
    value, scale = V.normalize(v)
    if scale <= 0:
        return str(value * V.pow10(-scale)).encode()
    text = str(abs(value)).rjust(scale + 1, "0")
    return (("-" if value < 0 else "") + text[:-scale] + "." + text[-scale:]).encode()


def _zero(v: Any) -> bool:
    return type(v) is Fig and v.name == "ZERO"


def _filling(v: Any) -> bool:
    return type(v) is Fig or (type(v) is Str and v.all)


def _ordinals(literal: Any) -> list[int]:
    if isinstance(literal, Num):
        return [int(literal.value) - 1]
    if isinstance(literal, Fig):
        return [FIG_BYTE[literal.name]]
    return [ord(c) for c in literal.value]


__all__ = ["Block", "Decimal", "Fault", "Field", "Machine", "NotModelled", "StepLimit"]
