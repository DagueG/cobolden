"""Data layout: PICTURE clauses, storage sizes, offsets and name resolution."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .ast import DataEntry, Program, Ref

GROUP, NUM, ALPHA, ALNUM, AEDIT, NEDIT, FLOAT, INDEX, POINTER = (
    "group", "num", "alpha", "alnum", "aedit", "nedit", "float", "index", "pointer")


class LayoutError(Exception):
    def __init__(self, message: str, file: str = "", line: int = 0):
        super().__init__(f"{file}:{line}: {message}" if file else message)
        self.file, self.line, self.message = file, line, message


@dataclass(frozen=True, slots=True)
class Dialect:
    """The points where compilers differ and results change."""

    name: str
    binary_sizes: tuple[tuple[int, int], ...]  # (max digits, bytes)
    binary_truncate: bool = True
    pretty: bool = True  # DISPLAY shows the sign first and the decimal point
    unwind: bool = False  # the end of any active PERFORM returns, not only the latest

    def binary_size(self, digits: int) -> int:
        for limit, size in self.binary_sizes:
            if digits <= limit:
                return size
        raise LayoutError(f"binary field with {digits} digits")


# cobc -std=default and -std=cobol85
GNU = Dialect("gnu", ((2, 1), (4, 2), (9, 4), (18, 8), (38, 16)))
# cobc -std=ibm, and Enterprise COBOL with TRUNC(BIN)
IBM = Dialect("ibm", ((4, 2), (9, 4), (18, 8), (38, 16)), binary_truncate=False, pretty=False, unwind=True)


# --------------------------------------------------------------------------
# PICTURE
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pic:
    kind: str
    size: int  # character positions
    digits: int
    scale: int  # digits after the assumed point; negative with trailing P
    signed: bool
    symbols: str  # expanded string, CR and DB as "C" and "D" pairs


_REPEAT = re.compile(r"(.)\((\d+)\)")


def parse_pic(text: str, currency: str = "$", comma: bool = False) -> Pic:
    source = text.upper()
    s = _REPEAT.sub(lambda m: m.group(1) * int(m.group(2)), source)
    if "(" in s or not s:
        raise LayoutError(f"bad PICTURE {text}")
    if comma:
        s = s.translate({44: 46, 46: 44})
    if currency != "$":
        s = s.replace(currency, "$")
    body = s.replace("CR", "cc").replace("DB", "dd")
    letters = set(body)
    if letters <= set("SVP9"):
        digits = body.count("9") + body.count("P")
        scale = _scale(body, "9")
        return Pic(NUM, body.count("9"), digits, scale, "S" in body, body)
    if letters <= {"A"}:
        return Pic(ALPHA, len(body), 0, 0, False, body)
    if letters <= set("XA9"):
        return Pic(ALNUM, len(body), 0, 0, False, body)
    if letters & set("XA") and letters <= set("XA9B0/"):
        return Pic(AEDIT, len(body), 0, 0, False, body)
    if letters <= {"A", "B"}:
        return Pic(AEDIT, len(body), 0, 0, False, body)
    if not letters <= set("9ZVPB0/,.*+-$cd"):
        raise LayoutError(f"bad PICTURE {text}")
    digits, scale = _edited_digits(body)
    size = sum(1 for c in body if c not in "VP")
    return Pic(NEDIT, size, digits, scale, bool(letters & set("+-cd")), body)


def _scale(body: str, digit: str) -> int:
    if "V" in body:
        after = body.split("V", 1)[1]
        return sum(1 for c in after if c in digit + "P")
    if body.lstrip("S").startswith("P"):
        return sum(1 for c in body if c in digit + "P")
    if body.endswith("P"):
        return -body.count("P")
    return 0


def _edited_digits(body: str) -> tuple[int, int]:
    """Digit positions of an edited picture. A floating string holds one digit
    fewer than its length."""
    floating = ""
    for c in "+-$":
        if body.count(c) > 1:
            floating = c
    digits = scale = 0
    after = False
    seen_float = False
    for c in body:
        if c in ".V":
            after = True
            continue
        if c == floating:
            if not seen_float:
                seen_float = True
                continue
        elif c not in "9Z*P":
            continue
        digits += 1
        scale += after
    if "P" in body and not after:
        scale = -body.count("P") if body.endswith("P") else digits
    return digits, scale


# --------------------------------------------------------------------------
# Items
# --------------------------------------------------------------------------


@dataclass(slots=True, eq=False)
class Type:
    """Everything needed to read or write a field, except where it is."""

    kind: str
    usage: str = "DISPLAY"
    digits: int = 0
    scale: int = 0
    signed: bool = False
    sign_leading: bool = False
    sign_separate: bool = False
    justified: bool = False
    blank_zero: bool = False
    symbols: str = ""
    truncate: bool = True
    currency: str = "$"
    comma: bool = False


TEXT = Type(ALNUM)


@dataclass(slots=True, eq=False)
class Dim:
    stride: int
    maximum: int
    minimum: int
    depending: Ref | None
    item: "Item"


@dataclass(slots=True, eq=False)
class Item:
    name: str
    entry: DataEntry
    type: Type
    offset: int = 0
    size: int = 0  # one occurrence
    dims: tuple[Dim, ...] = ()
    parent: "Item | None" = None
    children: list["Item"] = field(default_factory=list)
    record: "Record" = None  # type: ignore[assignment]
    odo: Dim | None = None  # table of variable length inside this group
    owner: Program = None  # type: ignore[assignment]

    def path(self) -> list[str]:
        out, node = [], self.parent
        while node:
            if node.name:
                out.append(node.name)
            node = node.parent
        if self.record.file:
            out.append(self.record.file)
        return out

    def label(self) -> str:
        return self.name or "FILLER"


@dataclass(slots=True, eq=False)
class Record:
    """A level 01 or 77 entry and the storage it lives in."""

    root: Item
    storage: "Storage"
    file: str = ""


@dataclass(slots=True, eq=False)
class Storage:
    name: str
    section: str
    size: int = 0
    records: list[Record] = field(default_factory=list)
    external: str = ""
    program: Program = None  # type: ignore[assignment]


@dataclass(slots=True, eq=False)
class IndexName:
    """INDEXED BY name: a register, not part of the record."""

    name: str
    table: Item


class Layout:
    """Storage of one program, plus its name table."""

    def __init__(self, program: Program, dialect: Dialect, outer: "Layout | None" = None):
        self.program, self.dialect, self.outer = program, dialect, outer
        self.names: dict[str, list[Item]] = {}
        self.conditions: dict[str, list[tuple[DataEntry, Item]]] = {}
        self.indexes: dict[str, IndexName] = {}
        self.storages: list[Storage] = []
        self.records: list[Record] = []
        self.file_storage: dict[str, Storage] = {}
        self.using: set[str] = {name for _, name in program.using}
        for entry in program.data:
            self._record(entry)

    # -- building ----------------------------------------------------------

    def _record(self, entry: DataEntry) -> None:
        root = self._item(entry, None, ())
        self._place(root, 0)
        storage = None
        if entry.redefines:
            target = next((r for r in reversed(self.records) if r.root.name == entry.redefines), None)
            if target is None:
                raise LayoutError(f"{entry.redefines} is not defined before {entry.name}", entry.file, entry.line)
            storage = target.storage
        elif entry.fd:
            storage = self.file_storage.get(entry.fd)
            if storage is None:
                area = self.program.files[entry.fd].same_area
                if area:
                    for name, other in self.file_storage.items():
                        if self.program.files[name].same_area == area:
                            storage = other
            if storage is None:
                storage = Storage(entry.fd, "FILE", program=self.program)
                if self.program.files[entry.fd].external:
                    storage.external = "FD " + entry.fd
                self.storages.append(storage)
            self.file_storage[entry.fd] = storage
        if storage is None:
            storage = Storage(entry.name, entry.section, program=self.program)
            if entry.external:
                storage.external = entry.name
            self.storages.append(storage)
        record = Record(root, storage, entry.fd)
        storage.size = max(storage.size, self.full_size(root))
        storage.records.append(record)
        self.records.append(record)
        self._register(root, record)

    def _register(self, item: Item, record: Record) -> None:
        item.record = record
        item.owner = self.program
        if item.name:
            self.names.setdefault(item.name, []).append(item)
        for child in item.entry.children:
            if child.level == 88:
                self.conditions.setdefault(child.name, []).append((child, item))
        for child in item.children:
            self._register(child, record)

    def _item(self, e: DataEntry, parent: Item | None, inherited: tuple[Any, ...]) -> Item:
        usage = e.usage or (inherited[0] if inherited else "")
        sign = (e.sign_leading, e.sign_separate) if e.sign_leading is not None else (inherited[1] if inherited else (None, False))
        item = Item(e.name, e, None, parent=parent)  # type: ignore[arg-type]
        members = [c for c in e.children if c.level not in (66, 88)]
        if members and not e.pic:
            item.type = Type(GROUP)
            for child in members:
                item.children.append(self._item(child, item, (usage, sign)))
            return item
        item.type = self._elementary(e, usage or "DISPLAY", sign)
        return item

    def _elementary(self, e: DataEntry, usage: str, sign: tuple[bool | None, bool]) -> Type:
        if usage in ("COMP-1", "COMP-2"):
            return Type(FLOAT, usage, signed=True)
        if usage == "INDEX":
            return Type(INDEX, usage, digits=9, signed=True)
        if usage == "POINTER":
            return Type(POINTER, usage)
        if not e.pic:
            if usage in ("COMP", "COMP-5"):
                return Type(NUM, usage, digits=9, signed=True)
            if e.level in (1, 77) and e.section == "LINKAGE" or e.value is not None:
                size = len(e.value.value) if hasattr(e.value, "value") and isinstance(e.value.value, str) else 1
                return Type(ALNUM, symbols="X" * size)
            raise LayoutError(f"{e.name or 'FILLER'} needs a PICTURE", e.file, e.line)
        p = self.program
        try:
            pic = parse_pic(e.pic, p.currency, p.decimal_comma)
        except LayoutError as exc:
            raise LayoutError(exc.message, e.file, e.line) from None
        t = Type(pic.kind, usage, pic.digits, pic.scale, pic.signed, bool(sign[0]), sign[1] and pic.signed, e.justified,
                 e.blank_zero, pic.symbols, currency=p.currency, comma=p.decimal_comma)
        if pic.kind != NUM and usage != "DISPLAY":
            raise LayoutError(f"USAGE {usage} needs a numeric PICTURE", e.file, e.line)
        if e.blank_zero and pic.kind == NUM:
            t.kind = NEDIT
        t.truncate = self.dialect.binary_truncate and usage != "COMP-5"
        return t

    def elementary_size(self, item: Item) -> int:
        t = item.type
        if t.kind in (INDEX,):
            return 4
        if t.kind == POINTER:
            return 8
        if t.kind == FLOAT:
            return 4 if t.usage == "COMP-1" else 8
        if t.usage in ("COMP", "COMP-5"):
            return self.dialect.binary_size(t.digits)
        if t.usage == "COMP-3":
            return (t.symbols.count("9") + t.symbols.count("P") * 0) // 2 + 1
        if t.kind == NUM:
            return t.symbols.count("9") + (1 if t.sign_separate else 0)
        return sum(1 for c in t.symbols if c not in "VPS")

    def _place(self, item: Item, offset: int) -> int:
        """Assign offsets; returns the size of one occurrence."""
        item.offset = offset
        if item.type.kind != GROUP:
            item.size = self.elementary_size(item)
            return item.size
        here = offset
        end = offset
        previous: dict[str, Item] = {}
        for child in item.children:
            if child.entry.redefines:
                base = previous.get(child.entry.redefines)
                if base is None:
                    raise LayoutError(f"{child.entry.redefines} is not defined before {child.label()}", child.entry.file,
                                      child.entry.line)
                self._place(child, base.offset)
                end = max(end, child.offset + self.full_size(child))
                here = max(here, end)
            else:
                here = end
                if child.entry.synchronized or self._has_sync(child):
                    align = self._alignment(child)
                    here += -(here) % align
                self._place(child, here)
                end = here + self.full_size(child)
            if child.name:
                previous[child.name] = child
            if child.entry.depending is not None:
                item.odo = Dim(child.size, child.entry.occurs, child.entry.occurs_min, child.entry.depending, child)
            elif child.odo is not None:
                item.odo = child.odo
        item.size = end - offset
        return item.size

    def _has_sync(self, item: Item) -> bool:
        return False

    def _alignment(self, item: Item) -> int:
        t = item.type
        if t.usage in ("COMP", "COMP-5", "COMP-1", "COMP-2", "INDEX", "POINTER"):
            return min(self.elementary_size(item), 8)
        return 1

    @staticmethod
    def full_size(item: Item) -> int:
        return item.size * (item.entry.occurs or 1)

    def finish(self) -> None:
        """Dimensions, once every size is known."""
        for record in self.records:
            self._dims(record.root, ())

    def _dims(self, item: Item, outer: tuple[Dim, ...]) -> None:
        e = item.entry
        if e.occurs:
            outer = (*outer, Dim(item.size, e.occurs, e.occurs_min, e.depending, item))
        item.dims = outer
        for name in e.indexes:
            self.indexes[name] = IndexName(name, item)
        for child in item.children:
            self._dims(child, outer)
        for child in e.children:
            if child.level == 66:
                self._renames(child, item)

    def _renames(self, e: DataEntry, root: Item) -> None:
        low = self._inside(e.renames[0], root)  # type: ignore[index]
        high = self._inside(e.renames[1], root) if e.renames[1] else low  # type: ignore[index]
        if high is low:
            item = Item(e.name, e, low.type, low.offset, low.size, (), root)
        else:
            item = Item(e.name, e, Type(GROUP), low.offset, high.offset + self.full_size(high) - low.offset, (), root)
        item.record, item.owner = root.record, self.program
        self.names.setdefault(e.name, []).append(item)

    def _inside(self, ref: Ref, root: Item) -> Item:
        found = [x for x in self.names.get(ref.name, []) if x.record is root.record and _matches(x, ref.quals)]
        if len(found) != 1:
            raise LayoutError(f"{ref.name} in RENAMES", ref.file, ref.line)
        return found[0]

    # -- lookup ------------------------------------------------------------

    def find(self, ref: Ref) -> Item | None:
        layout: Layout | None = self
        while layout:
            found = [x for x in layout.names.get(ref.name, []) if _matches(x, ref.quals)]
            if layout is not self:
                found = [x for x in found if _is_global(x)]
            if len(found) > 1 and ref.quals:
                exact = [x for x in found if x.parent and x.parent.name == ref.quals[0]]
                found = exact if len(exact) == 1 else found
            if len(found) > 1:
                # A program may be sloppy as long as cobc accepts it: an
                # unqualified level 01 wins over members of the same name.
                top = [x for x in found if x.parent is None]
                if len(top) == 1:
                    return top[0]
                raise LayoutError(f"{ref.name} is ambiguous", ref.file, ref.line)
            if found:
                return found[0]
            layout = layout.outer
        return None

    def find_condition(self, ref: Ref) -> tuple[DataEntry, Item] | None:
        layout: Layout | None = self
        while layout:
            found = [
                (e, x) for e, x in layout.conditions.get(ref.name, [])
                if not ref.quals or _chain((x.name, *x.path()), ref.quals)
            ]
            if layout is not self:
                found = [(e, x) for e, x in found if _is_global(x)]
            if len(found) > 1:
                raise LayoutError(f"{ref.name} is ambiguous", ref.file, ref.line)
            if found:
                return found[0]
            layout = layout.outer
        return None

    def find_index(self, name: str) -> IndexName | None:
        layout: Layout | None = self
        while layout:
            if name in layout.indexes:
                index = layout.indexes[name]
                if layout is self or _is_global(index.table):
                    return index
            layout = layout.outer
        return None


def _chain(path: tuple[str, ...], quals: tuple[str, ...]) -> bool:
    i = 0
    for name in path:
        if i < len(quals) and name == quals[i]:
            i += 1
    return i == len(quals)


def _matches(item: Item, quals: tuple[str, ...]) -> bool:
    return not quals or _chain(tuple(item.path()), quals)


def _is_global(item: Item) -> bool:
    node = item
    while node.parent:
        node = node.parent
    return node.entry.is_global
