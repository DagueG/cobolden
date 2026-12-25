"""Files: sequential, line sequential, relative and indexed, plus SORT.

Files live in memory in a :class:`Disk`. A test case is a disk to start with;
its expected result is the disk afterwards. ``export`` and ``load`` in
``runner.py`` turn them into real files for GnuCOBOL.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from functools import cmp_to_key
from typing import Any

from . import values as V
from .ast import FileEntry, Ref, Stmt, Str
from .layout import NUM, Type


@dataclass(slots=True)
class Dataset:
    organization: str
    records: list[Any] = field(default_factory=list)  # sequential: bytes; relative: (number, bytes); indexed: bytes
    keys: tuple[tuple[int, int], ...] = ()  # (offset, size), primary first
    duplicates: tuple[bool, ...] = ()
    text: list[bytes] = field(default_factory=list)  # printed lines, see ``lines``
    maximum: int = 0
    minimum: int = 0
    serial: dict[tuple[int, bytes], int] = field(default_factory=dict)  # order of duplicate alternate keys
    clock: int = 0
    unfinished: bool = False  # the last printed line has no end yet
    owed: bool = False  # CLOSE will end it

    def copy(self) -> Dataset:
        return Dataset(self.organization, list(self.records), self.keys, self.duplicates, list(self.text), self.maximum, self.minimum,
                       dict(self.serial), self.clock, self.unfinished, self.owed)

    # A report is what the printer gets: lines, where a new page or a line
    # printed over the one before counts as a line of its own.

    def new_line(self) -> None:
        if not self.unfinished:
            self.text.append(b"")
        self.unfinished = False

    def advance(self, by: Any) -> None:
        if by in ("PAGE", 0):
            self.text.append(PAGE if by == "PAGE" else OVER)
            self.unfinished = False
        for _ in range(by if by != "PAGE" else 0):
            self.new_line()

    def print(self, data: bytes) -> None:
        if self.unfinished:
            self.text[-1] = bytes(self.text[-1]) + bytes(data)
        else:
            self.text.append(data)
        self.unfinished = True

    def finish(self) -> None:
        if self.owed:
            self.new_line()
        self.owed = False


PAGE, OVER = b"\f", b"\r"


def lines(raw: bytes, organization: str = "", low: int = 0, high: int = 0) -> list[bytes]:
    """The lines of a report, from the file. GnuCOBOL gives the records of a
    SEQUENTIAL one their whole size, with their length first if it varies."""
    parts, at = [], 0
    if organization == "SEQUENTIAL":
        while at < len(raw):
            size = 1 if raw[at] in b"\n\f\r" else high if low == high else int.from_bytes(raw[at : at + 2], "big")
            at += 4 if size != 1 and low != high else 0
            parts.append(raw[at : at + max(size, 1)])
            at += max(size, 1)
    else:
        parts = [x for x in re.split(rb"([\n\f\r])", raw) if x]
    printed = Dataset("")
    for x in parts:
        if x == b"\n":
            printed.new_line()
        elif x in (PAGE, OVER):
            printed.advance("PAGE" if x == PAGE else 0)
        else:
            printed.print(x)
    return [x.rstrip(b" ") for x in printed.text]


def settle(disk: Disk, reports: set[str]) -> None:
    """At the end of a run, a report is its lines."""
    for name, data in disk.files.items():
        if name in reports and (data.text or not data.records):
            data.finish()
            data.records = [x.rstrip(b" ") for x in data.text]


class Disk:
    def __init__(self) -> None:
        self.files: dict[str, Dataset] = {}
        self.locked: set[str] = set()

    def copy(self) -> Disk:
        out = Disk()
        out.files = {name: data.copy() for name, data in self.files.items()}
        return out


def operation(name: str) -> Any:
    """Let a test case make the n-th OPEN, READ... of a file fail."""

    def wrap(method: Any) -> Any:
        def run(self: Handle, m: Any, *args: Any) -> Any:
            path = self.path(m)
            key = (path, name)
            count = m.operations.get(key, 0) + 1
            m.operations[key] = count
            self.operation = (path, name, count)
            status = m.faults.get((path, name, count))
            if status is None:
                return method(self, m, *args)
            return (status, False) if name == "WRITE" else status

        return run

    return wrap


class Handle:
    """A file as one program sees it."""

    def __init__(self, entry: FileEntry):
        self.entry = entry
        self.mode = ""
        self.wanted = ""  # mode of the last OPEN, for USE ... ON INPUT
        self.status = "00"
        self.data: Dataset | None = None
        self.at = 0  # next record to read
        self.current: Any = None  # last record read (index or key)
        self.can_rewrite = False
        self.ended = False
        self.key = 0  # key of reference
        self.locked = False
        self.last_size = 0
        self.last_key: Any = None
        self.lines_on_page = 0
        self.missing = False
        self.moved: Any = None
        self.operation: Any = None  # last (path, verb, count)

    # -- description -------------------------------------------------------

    def path(self, m: Any) -> str:
        assign = self.entry.assign
        if isinstance(assign, Str):
            return assign.value
        if isinstance(assign, Ref):
            item = assign.item
            if item is None:
                item = m.inst.layout.find(Ref(assign.name))
            if item is not None:
                return m.field(Ref(assign.name, item=item)).raw().decode("latin-1").strip()
            return assign.name.split("-")[-1] if "-S-" in assign.name else assign.name
        return self.entry.name

    def area(self, m: Any) -> tuple[Any, int]:
        inst = m.inst
        while inst:
            storage = inst.layout.file_storage.get(self.entry.name)
            if storage is not None and self.entry.name in inst.files:
                return inst.places[id(storage)]
            inst = inst.outer
        raise V.DivideByZero

    def sizes(self, m: Any) -> tuple[int, int]:
        """Smallest and largest record."""
        e = self.entry
        inst = m.inst
        while inst and e.name not in inst.layout.file_storage:
            inst = inst.outer
        layout = inst.layout
        items = [r.root for r in layout.records if r.file == e.name]
        full = [x.size for x in items]
        low = [x.size - x.odo.stride * (x.odo.maximum - x.odo.minimum) if x.odo else x.size for x in items]
        smallest, largest = min(low), max(full)
        if e.varying:
            smallest = e.varying[0] or smallest
            largest = max(e.varying[1], largest) if e.varying[1] else largest
        elif e.record_size and e.record_size[0] != e.record_size[1]:
            smallest, largest = min(e.record_size[0], smallest), max(e.record_size[1], largest)
        elif e.record_size and largest < e.record_size[1] and e.organization == "SEQUENTIAL":
            largest = e.record_size[1]  # GnuCOBOL then takes the records for variable ones
        return smallest, largest

    def variable(self, m: Any) -> bool:
        low, high = self.sizes(m)
        return low != high

    def key_specs(self, m: Any) -> tuple[tuple[tuple[int, int], ...], tuple[bool, ...]]:
        specs, duplicates = [], []
        for ref, dup in [(self.entry.record_key, False), *self.entry.alternate_keys]:
            item = ref.item or m.resolve(ref)
            specs.append((item.offset, item.size))
            duplicates.append(dup)
        return tuple(specs), tuple(duplicates)

    # -- open and close ----------------------------------------------------

    @operation("OPEN")
    def open(self, m: Any, mode: str) -> str:
        e = self.entry
        self.wanted = mode
        if self.locked:
            return "38"
        if self.mode:
            return "41"
        path = self.path(m)
        data = m.disk.files.get(path)
        low, high = self.sizes(m)
        organization = e.organization
        self.missing = False
        self.lines_on_page = 0
        created = False
        if mode == "OUTPUT" or data is None:
            if mode in ("INPUT", "I-O", "EXTEND"):
                if not e.optional:
                    return "35"
                created = True
                self.missing = mode == "INPUT"
            data = Dataset(organization, maximum=high, minimum=low)
            if organization == "INDEXED":
                data.keys, data.duplicates = self.key_specs(m)
            if not self.missing:
                m.disk.files[path] = data
        elif data.organization != organization and {data.organization, organization} != {"SEQUENTIAL", "LINE SEQUENTIAL"} or organization == "INDEXED" and data.keys and self.key_specs(m)[0] != data.keys:
            return "39"
        elif organization != "INDEXED" and data.maximum and (data.maximum, data.minimum) != (high, low) and data.records and organization != "LINE SEQUENTIAL":
            if data.maximum > high:
                pass
        self.data = data
        self.mode = mode
        self.at = 0
        self.key = 0
        self.current = self.last_key = None
        self.ended = False
        self.can_rewrite = False
        self.moved = None
        if mode == "EXTEND":
            self.at = len(data.records)
            if not data.text and data.records and organization in ("SEQUENTIAL", "LINE SEQUENTIAL"):
                data.unfinished = organization == "SEQUENTIAL"
                data.text = [b"".join(map(bytes, data.records))] if data.unfinished else list(data.records)
            if organization == "RELATIVE" and data.records:
                self.last_key = data.records[-1][0]
            if organization == "INDEXED" and data.records:
                self.last_key = self.key_of(data.records[-1], 0)
        if e.linage:
            m.store((1, 0), m.inst.linage[e.name], False, False)
        return "05" if created else "00"

    @operation("CLOSE")
    def close(self, m: Any, option: str) -> str:
        if not self.mode:
            return "42"
        if option == "REEL":
            return "07"
        self.shut(m)
        self.locked = option == "LOCK"
        return "00"

    def shut(self, m: Any) -> None:
        if self.mode in ("OUTPUT", "EXTEND") and self.data is not None:
            self.data.finish()
        self.mode = ""

    # -- keys --------------------------------------------------------------

    def key_of(self, record: bytes, k: int) -> bytes:
        offset, size = self.data.keys[k]  # type: ignore[union-attr]
        return record[offset : offset + size]

    def ordered(self, k: int) -> list[bytes]:
        """Records in the order of key ``k``, duplicates in write order."""
        records = self.data.records  # type: ignore[union-attr]
        if k == 0:
            return records
        return sorted(records, key=lambda r: self.position(r, k))

    def position(self, record: bytes, k: int) -> tuple[Any, ...]:
        if k == 0:
            return (self.key_of(record, 0),)
        return self.key_of(record, k), self.data.serial.get((k, self.key_of(record, 0)), 0)  # type: ignore[union-attr]

    def _stamp(self, record: bytes, old: bytes | None = None) -> None:
        """Remember when each alternate key was written."""
        data = self.data
        assert data is not None
        for k in range(1, len(data.keys)):
            if old is None or self.key_of(old, k) != self.key_of(record, k):
                data.clock += 1
                data.serial[k, self.key_of(record, 0)] = data.clock

    def _which_key(self, m: Any, ref: Ref | None) -> int:
        if ref is None:
            return 0
        item = ref.item or m.resolve(ref)
        keys = [self.entry.record_key, *(r for r, _ in self.entry.alternate_keys)]
        for k, key in enumerate(keys):
            if (key.item or m.resolve(key)) is item:  # type: ignore[union-attr]
                return k
        for k, (offset, size) in enumerate(self.data.keys):  # type: ignore[union-attr]
            if item.offset == offset and item.size <= size and item.record.file == self.entry.name:
                return k
        return -1  # not a key of this file

    def _record_number(self, m: Any) -> int:
        return m.integer(self.entry.relative_key) if self.entry.relative_key is not None else 0

    # -- reading -----------------------------------------------------------

    def deliver(self, m: Any, data: bytes) -> str:
        block, off = self.area(m)
        low, high = self.sizes(m)
        status = "00"
        cells = getattr(data, "cells", None)
        if len(data) > high:
            data = data[:high]
            status = "04"
        elif len(data) < low:
            status = "04"
        size = len(data)
        if self.entry.organization == "LINE SEQUENTIAL":
            data = data.ljust(high)
            size, status = high, "00"
        elif self.entry.organization != "SEQUENTIAL" or not self.variable(m):
            data = data.ljust(high) if len(data) < high and self.entry.organization == "SEQUENTIAL" else data
        m.poke(block, off, data, cells)
        self.last_size = size
        if self.entry.varying and self.entry.varying[2] is not None:
            m.store((size, 0), m.field(self.entry.varying[2]), False, False)
        return status

    @operation("READ")
    def read(self, m: Any, direction: str, key: Ref | None, invalid: bool) -> str:
        if self.mode not in ("INPUT", "I-O"):
            return "47"
        e = self.entry
        self.can_rewrite = False
        sequential = e.access == "SEQUENTIAL" or direction != "" or (e.access == "DYNAMIC" and direction != "")
        if e.organization in ("SEQUENTIAL", "LINE SEQUENTIAL"):
            sequential = True
        if sequential:
            return self._read_next(m, direction)
        if self.missing:
            return "23"
        records = self.data.records  # type: ignore[union-attr]
        if e.organization == "RELATIVE":
            number = self._record_number(m)
            for k, (n, data) in enumerate(records):
                if n == number:
                    self.current, self.at, self.ended = n, k + 1, False
                    self.can_rewrite = True
                    return self.deliver(m, data)
            return "23"
        which = self._which_key(m, key)
        if which < 0:
            return "23"
        block, off = self.area(m)
        offset, size = self.data.keys[which]  # type: ignore[union-attr]
        wanted = bytes(block.data[off + offset : off + offset + size])
        if m.symbolic is not None:
            m.symbolic.lookup(self, block, off + offset, size, which, wanted)
        order = self.ordered(which)
        for k, data in enumerate(order):
            if self.key_of(data, which) == wanted:
                self.key, self.at, self.ended = which, k + 1, False
                self.current = self.key_of(data, 0)
                self.can_rewrite = True
                self.moved = None
                return self.deliver(m, data)
        return "23"

    def _read_next(self, m: Any, direction: str) -> str:
        if self.ended and direction != "PREVIOUS":
            return "46"
        if self.missing:
            self.ended = True
            return "10"
        e = self.entry
        records = self.ordered(self.key) if e.organization == "INDEXED" else self.data.records  # type: ignore[union-attr]
        if e.organization == "INDEXED" and self.moved is not None:
            # The position is a key, not a number: records may have been
            # added or removed since the last READ.
            keys = [self.position(r, self.key) for r in records]
            self.at = bisect_right(keys, self.moved)
        elif e.organization == "RELATIVE" and self.moved is not None:
            self.at = bisect_right([n for n, _ in records], self.moved)
        if direction == "PREVIOUS":
            self.at -= 2
            if self.at < 0:
                self.at = 0
                self.ended = True
                return "10"
        if m.symbolic is not None:
            m.symbolic.reading(self, self.at, len(records))
        if self.at >= len(records):
            self.ended = True
            return "10"
        record = records[self.at]
        self.at += 1
        self.ended = False
        if e.organization == "RELATIVE":
            number, data = record
            if e.relative_key is not None:
                target = m.field(e.relative_key)
                if number >= V.pow10(target.type.digits):
                    return "14"
                m.store((number, 0), target, False, False)
            self.current = self.moved = number
        elif e.organization == "INDEXED":
            data = record
            self.current = self.key_of(data, 0)
            self.moved = self.position(data, self.key)
        else:
            data = record
            self.current = self.at - 1
        self.can_rewrite = True
        status = self.deliver(m, data)
        if e.organization == "INDEXED" and self.key and status == "00" and self.at < len(records):
            if self.key_of(records[self.at], self.key) == self.key_of(data, self.key):
                status = "02"
        return status

    @operation("START")
    def start(self, m: Any, op: str, ref: Ref | None) -> str:
        if self.mode not in ("INPUT", "I-O"):
            return "47"
        if self.missing:
            return "23"
        e = self.entry
        if e.organization == "RELATIVE":
            wanted: Any = self._record_number(m)
            keys: list[Any] = [n for n, _ in self.data.records]  # type: ignore[union-attr]
        else:
            which = self._which_key(m, ref)
            if which < 0:
                return "23"
            block, off = self.area(m)
            item = ref.item if ref is not None else e.record_key.item or m.resolve(e.record_key)  # type: ignore[union-attr]
            offset = self.data.keys[which][0]  # type: ignore[union-attr]
            size = min(item.size, self.data.keys[which][1])  # type: ignore[union-attr]
            wanted = bytes(block.data[off + offset : off + offset + size])
            keys = [self.key_of(r, which)[:size] for r in self.ordered(which)]
            self.key = which
            if m.symbolic is not None:
                m.symbolic.lookup(self, block, off + offset, size, which, wanted)
        self.ended = False
        self.moved = None
        low, high = bisect_left(keys, wanted), bisect_right(keys, wanted)
        at = {"=": low if low != high else -1, ">=": low, ">": high, "<": low - 1, "<=": high - 1}.get(op, -1)
        if at < 0 or at >= len(keys):
            self.ended = True
            return "23"
        self.at = at
        return "00"

    # -- writing -----------------------------------------------------------

    @operation("WRITE")
    def write(self, m: Any, record: Any, advancing: Any) -> tuple[str, bool]:
        e = self.entry
        allowed = ("OUTPUT", "EXTEND") if e.access == "SEQUENTIAL" or e.organization in ("SEQUENTIAL", "LINE SEQUENTIAL") else (
            "OUTPUT", "I-O", "EXTEND")
        if self.mode not in allowed:
            return "48", False
        block, off = self.area(m)
        size = record.size
        low, high = self.sizes(m)
        if e.varying and e.varying[2] is not None:
            size = m.integer(e.varying[2])
        if size > high or size < low:
            return "44", False
        if e.varying is None and not self.variable(m):
            size = high
        data = m.snapshot(type(record)(block, off, size, record.type)) if hasattr(record, "type") else bytes(block.data[off : off + size])
        records = self.data.records  # type: ignore[union-attr]
        self.last_size = size
        if e.organization in ("SEQUENTIAL", "LINE SEQUENTIAL"):
            page = False
            if e.organization == "LINE SEQUENTIAL":
                data = data.rstrip(b" ")
            if advancing is not None or e.linage:
                page = self._print(m, data, advancing)
            else:
                self.data.print(data)  # type: ignore[union-attr]
                if e.organization == "LINE SEQUENTIAL":
                    self.data.new_line()  # type: ignore[union-attr]
                    self.data.owed = False  # type: ignore[union-attr]
            records.append(data)
            return "00", page
        if e.organization == "RELATIVE":
            if e.access == "SEQUENTIAL":
                number = (self.last_key or 0) + 1
                if e.relative_key is not None:
                    target = m.field(e.relative_key)
                    if number >= V.pow10(target.type.digits):
                        return "24", False
                    m.store((number, 0), target, False, False)
            else:
                number = self._record_number(m)
                if number < 1:
                    return "24", False
            at = bisect_left([n for n, _ in records], number)
            if at < len(records) and records[at][0] == number:
                return "22", False
            records.insert(at, (number, data))
            if self.at > at and self.mode != "OUTPUT":
                self.at += 1
            self.last_key = number
            return "00", False
        key = self.key_of(data, 0)
        if e.access == "SEQUENTIAL" and self.last_key is not None and key <= self.last_key:
            return ("22" if key == self.last_key else "21"), False
        status = self._check_alternates(data, None)
        at = bisect_left([self.key_of(r, 0) for r in records], key)
        if at < len(records) and self.key_of(records[at], 0) == key:
            return "22", False
        if status == "22":
            return "22", False
        records.insert(at, data)
        self._stamp(data)
        self.last_key = key
        return status, False

    def _check_alternates(self, data: bytes, skip: bytes | None) -> str:
        status = "00"
        for k in range(1, len(self.data.keys)):  # type: ignore[union-attr]
            key = self.key_of(data, k)
            for other in self.data.records:  # type: ignore[union-attr]
                if skip is not None and self.key_of(other, 0) == skip:
                    continue
                if self.key_of(other, k) == key:
                    if not self.data.duplicates[k]:  # type: ignore[union-attr]
                        return "22"
                    status = "02"
                    break
        return status

    def _print(self, m: Any, data: bytes, advancing: Any) -> bool:
        """Printed output. Returns True at end of page."""
        e = self.entry
        when, amount = advancing if advancing is not None else ("AFTER", None)
        page_break = amount in ("PAGE", "MNEMONIC")
        lines = 1 if amount is None else 0 if page_break else m.integer(amount)
        end = False
        if e.linage:
            size = m.integer(e.linage[0])
            footing = m.integer(e.linage[1]) if e.linage[1] is not None else 0
            counter = m.inst.linage[e.name]
            now = m.field_number(counter)[0]
            if page_break:
                now, lines = 1, 1
            else:
                now += lines
                if now > size:
                    now, end = 1, True
                elif footing and now >= footing:
                    end = True
            m.store((now, 0), counter, False, False)
        by = "PAGE" if page_break else lines
        if when == "AFTER":
            self.data.advance(by)  # type: ignore[union-attr]
            self.data.print(data)  # type: ignore[union-attr]
        else:
            self.data.print(data)  # type: ignore[union-attr]
            self.data.advance(by)  # type: ignore[union-attr]
        self.data.owed = when == "AFTER"  # type: ignore[union-attr]
        return end

    @operation("REWRITE")
    def rewrite(self, m: Any, record: Any) -> str:
        e = self.entry
        if self.mode != "I-O":
            return "49"
        block, off = self.area(m)
        size = m.integer(e.varying[2]) if e.varying and e.varying[2] is not None else record.size
        low, high = self.sizes(m)
        if e.varying is None and not self.variable(m):
            size = high
        data = m.snapshot(type(record)(block, off, size, record.type))
        records = self.data.records  # type: ignore[union-attr]
        if e.organization in ("SEQUENTIAL", "LINE SEQUENTIAL"):
            if not self.can_rewrite:
                return "43"
            if len(data) != len(records[self.current]):
                return "44"
            records[self.current] = data
            self.can_rewrite = False
            return "00"
        if size > high or size < low:
            return "44"
        if e.organization == "RELATIVE":
            if e.access == "SEQUENTIAL":
                if not self.can_rewrite:
                    return "43"
                number = self.current
            else:
                number = self._record_number(m)
            for k, (n, _) in enumerate(records):
                if n == number:
                    records[k] = (n, data)
                    self.can_rewrite = False
                    return "00"
            return "23"
        key = self.key_of(data, 0)
        if e.access == "SEQUENTIAL":
            if not self.can_rewrite:
                return "43"
            if key != self.current:
                return "21"
        for k, old in enumerate(records):
            if self.key_of(old, 0) == key:
                status = self._check_alternates(data, key)
                if status == "22":
                    return "22"
                records[k] = data
                self._stamp(data, old)
                self.can_rewrite = False
                return status
        return "23"

    @operation("DELETE")
    def delete(self, m: Any) -> str:
        e = self.entry
        if self.mode != "I-O":
            return "49"
        records = self.data.records  # type: ignore[union-attr]
        if e.access == "SEQUENTIAL":
            if not self.can_rewrite:
                return "43"
            wanted = self.current
        elif e.organization == "RELATIVE":
            wanted = self._record_number(m)
        else:
            block, off = self.area(m)
            offset, size = self.data.keys[0]  # type: ignore[union-attr]
            wanted = bytes(block.data[off + offset : off + offset + size])
            if m.symbolic is not None:
                m.symbolic.lookup(self, block, off + offset, size, 0, wanted)
        self.can_rewrite = False
        for k, record in enumerate(records):
            if (record[0] if e.organization == "RELATIVE" else self.key_of(record, 0)) == wanted:
                del records[k]
                if self.at > k:
                    self.at -= 1
                return "00"
        return "23"


# --------------------------------------------------------------------------
# SORT and MERGE
# --------------------------------------------------------------------------


def sort_statement(m: Any, s: Stmt) -> Any:
    a = s.a
    name = a["file"].name
    entry = None
    inst = m.inst
    while inst and entry is None:
        entry = inst.program.files.get(name)
        inst = inst.outer
    if entry is None:
        return _sort_table(m, s)
    run: list[bytes] = []
    m.sort_runs[name] = run
    handle = m.handle(name)
    if a["input"] is not None:
        first, last = m.range_of(a["input"][0], a["input"][1])
        signal = m.run_range(first, last)
        m.stmt = s
        if signal is not None:
            return signal
    else:
        for file in a["using"]:
            other = m.handle(file)
            status = other.open(m, "INPUT")
            m.set_status(other, status)
            if status[0] != "0":
                used, signal = m.declarative(other)
                if signal is not None:
                    return signal
                continue
            while True:
                status = other._read_next(m, "NEXT")
                m.set_status(other, status)
                if status[0] != "0":
                    break
                run.append(m.snapshot(m.fit(other, handle.sizes(m))))
            m.set_status(other, other.close(m, ""))
    fields = []
    for ascending, keys in a["keys"]:
        for key in keys:
            item = key.item or m.resolve(key)
            fields.append((ascending, item.offset, item.size, item.type))
    run.sort(key=cmp_to_key(lambda x, y: _order(m, fields, x, y, a["sequence"])))
    m.sort_runs[name] = run
    if a["output"] is not None:
        first, last = m.range_of(a["output"][0], a["output"][1])
        signal = m.run_range(first, last)
        m.stmt = s
        return signal
    for file in a["giving"]:
        other = m.handle(file)
        m.set_status(other, other.open(m, "OUTPUT"))
        block, off = other.area(m)
        low, high = other.sizes(m)
        for data in run:
            m.poke(block, off, data[:high].ljust(high), getattr(data, "cells", None))
            size = min(max(len(data), low), high)
            if other.entry.varying and other.entry.varying[2] is not None:
                m.store((size, 0), m.field(other.entry.varying[2]), False, False)
            record = type("R", (), {"size": size})()
            m.set_status(other, other.write(m, record, None)[0])
        m.set_status(other, other.close(m, ""))
    return None


def _order(m: Any, fields: list[tuple[bool, int, int, Type]], x: bytes, y: bytes, sequence: str) -> int:
    for ascending, offset, size, t in fields:
        p, q = x[offset : offset + size], y[offset : offset + size]
        if t.kind == NUM:
            order = V.compare(V.read_number(p, t), V.read_number(q, t))
        else:
            order = m.collate(p, q, sequence)
        if order:
            return order if ascending else -order
    return 0


def _sort_table(m: Any, s: Stmt) -> None:
    a = s.a
    ref = a["file"]
    item = ref.item or m.resolve(ref)
    block, base = m.place(item)
    count = item.entry.occurs
    if item.entry.depending is not None:
        count = m.integer(item.entry.depending)
    start = base + item.offset
    rows = [bytes(block.data[start + k * item.size : start + (k + 1) * item.size]) for k in range(count)]
    fields = []
    for ascending, keys in a["keys"] or [(up, [key]) for up, key in item.entry.keys]:
        for key in keys or [ref]:
            inner = key.item or m.resolve(key)
            fields.append((ascending, inner.offset - item.offset, inner.size, inner.type))
    rows.sort(key=cmp_to_key(lambda x, y: _order(m, fields, x, y, a["sequence"])))
    m.poke(block, start, b"".join(rows))
