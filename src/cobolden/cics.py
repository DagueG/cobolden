"""A small CICS and DB2, enough to run one task.

Files behave: a record written can be read back. Everything the outside world
decides (what the user typed, whether a program exists, what a query returned)
is an input of the test case. Each EXEC is also logged with the storage it
showed and received, which is what GnuCOBOL replays.
"""

from __future__ import annotations

import calendar
import time
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from . import values as V
from .ast import Num, Ref, Stmt, Str
from .files import Dataset
from .layout import ALNUM, ALPHA, GROUP, NEDIT, NUM, Item
from .machine import ENDLESS_TEXT, STOP, Field, Machine, NotModelled, StepLimit
from .online import LEAVE_CODE, areas, mark
from .parser import RESPONSES

NAMES = {code: name for name, code in RESPONSES.items()}
FILE_NOT_FOUND = 12

# Answers a healthy system can still give, on top of what the files imply.
SURPRISES = {
    "READ": (17,), "READNEXT": (17,), "READPREV": (17,), "STARTBR": (17,), "WRITE": (17,), "REWRITE": (17,), "DELETE": (17,),
    "RECEIVE MAP": (36,), "SEND MAP": (16,), "SEND TEXT": (16,), "SEND": (16,), "XCTL": (27,), "LINK": (27,), "INQUIRE PROGRAM": (27,),
    "WRITEQ TD": (44,), "WRITEQ TS": (18,), "READQ TS": (44, 26), "READQ TD": (23, 44), "RETRIEVE": (29,),
    "FETCH ANY": (113,), "FETCH CHILD": (113,), "ENQ": (55,), "RUN TRANSID": (28,), "PUT CONTAINER": (16,), "GET CONTAINER": (110,),
}
SQL_CODES = {
    "SELECT": (100, -911, -811), "FETCH": (100, -911), "INSERT": (-803, -911), "UPDATE": (100, -911), "DELETE": (100, -532, -911),
    "OPEN": (-911,), "CLOSE": (-501,), "CONNECT": (-30081,), "COMMIT": (-911,),
}
SQL_STATES = {0: b"00000", 100: b"02000", -803: b"23505", -811: b"21000", -532: b"23504", -911: b"40001", -501: b"24501", -30081: b"08001"}
# Status codes of DL/I, on top of blanks.
DLI_CODES = {"GU": ("GE", "AI"), "GN": ("GB", "GE", "AI"), "GNP": ("GE", "GB", "AI"), "ISRT": ("II", "AI"), "REPL": ("DA", "AI"),
             "DLET": ("DA", "AI"), "CHKP": ("AI",), "SCHD": ("TC", "TE"), "TERM": ("TG",)}
ENDLESS = 60  # the same EXEC of a run
ROWS = 2  # a cursor gives, to begin with
MOST = 250_000  # bytes given to one run
AIDS = {"ENTER": b"'", "CLEAR": b"_", "PA1": b"%", "PA2": b">", "PA3": b",", **{f"PF{n}": c.encode() for n, c in enumerate("123456789:#@ABCDEFGHI[.<", 1)}}
NAMED = ("PROGRAM", "TRANSID", "MAP", "DATASET", "FILE", "QUEUE")


@dataclass(slots=True)
class Call:
    """One EXEC of a run, as the replay needs it."""

    number: int  # see online.mark
    command: str
    before: list[bytes]
    after: list[bytes | None]  # None for an area that is only shown
    code: int = 0
    names: list[str] = field(default_factory=list)
    said: str = ""  # the program, map or file, when written in the statement
    written: str = ""  # every option that is not a variable

    def shown(self) -> list[tuple[str, bytes]]:
        """What the statement passes on. What was in an area that is about to
        be filled does not count."""
        return [(n, b) for n, b, a in zip(self.names, self.before, self.after) if a is None or n in ("RIDFLD", "COMMAREA", "LENGTH", "FLENGTH")]


@dataclass(slots=True)
class Browse:
    at: int
    last: int | None = None
    forward: bool = True


class _View:
    """What the symbolic layer needs to know about a file."""

    def __init__(self, name: str, data: Dataset):
        self.name, self.data = name, data
        self.entry = self

    def path(self, m: Any) -> str:
        return self.name


_LENGTHS: dict[int, tuple[Item, dict[int, int]]] = {}  # with the item, so that its number is not given to another one
_TYPED: dict[int, tuple[Item, list[tuple[int, int, int]]]] = {}


def _padded(f: Field, data: bytes) -> bytes:
    """A field that was typed comes with blanks after its text."""
    if f.item is None:
        return data
    if id(f.item) not in _TYPED:
        from .explorer import _elementary

        rows = _elementary(f.item, -f.item.offset)
        found = [(offset, *next(((o, z) for o, z, _, n in rows[k + 1 : k + 6] if n == name[:-1] + "I"), (0, 0)))
                 for k, (offset, size, t, name) in enumerate(rows) if t.kind == NUM and size == 2 and name.endswith("L")]
        _TYPED[id(f.item)] = f.item, [x for x in found if x[2]]
    out = bytearray(data)
    for at, offset, size in _TYPED[id(f.item)][1]:
        typed = int.from_bytes(data[at : at + 2], "big")
        if 0 < typed < size:
            text = out[offset + typed : offset + size]
            out[offset + typed : offset + size] = text.replace(b"\0", b" ")
    return bytes(out)


def _lengths(f: Field) -> dict[int, int]:
    """Bytes of the length of each screen field, with the largest value."""
    from .explorer import _elementary

    if f.item is None:
        return {}
    known = _LENGTHS.get(id(f.item))
    if known is None:
        known = _LENGTHS[id(f.item)] = f.item, {}
        rows = _elementary(f.item, -f.item.offset)
        for k, (offset, size, t, name) in enumerate(rows):
            if t.kind == NUM and size == 2 and name.endswith("L"):
                most = next((z for _, z, _, n in rows[k + 1 : k + 6] if n == name[:-1] + "I"), 0)
                if 0 < most < 256:
                    known[1].update({offset: 0, offset + 1: most})
    return known[1]


class Online:
    """Hook for ``Machine.exec_hook``; one instance serves one run."""

    def __init__(self, machine: Machine):
        self.m = machine
        self.log: list[Call] = []
        self.counts: dict[str, int] = defaultdict(int)
        self.browses: dict[str, Browse] = {}
        self.held: dict[str, bytes] = {}  # file -> key read for update
        self.abend_label: Any = None
        self.conditions: dict[str, Any] = {}
        self.aids: dict[str, Any] = {}
        self.ending = ""
        self.rows: dict[str, int] = defaultdict(int)  # cursor -> rows given since it was opened
        self.received = 0  # bytes

    # -- one statement -----------------------------------------------------

    def __call__(self, m: Machine, s: Stmt) -> Any:
        kind, command = s.a["kind"], s.a["command"]
        if kind == "SQL" and command.startswith("DECLARE"):
            return None
        shown = areas(s)
        fields = [m.field(ref) for _, ref, _ in shown]
        before = [m.snapshot(f) for f in fields]
        self.counts[command] += 1
        if self.counts[command] > ENDLESS and kind != "CICS":
            raise StepLimit(f"EXEC {kind} {command}{ENDLESS_TEXT}")
        signal = self.sql(s, command) if kind == "SQL" else self.dli(s, command) if kind == "DLI" else self.cics(s, command)
        code = 0
        if type(signal) is tuple:  # ("label", position among the labels, paragraph)
            code, signal = signal[1], signal[2]
        elif signal == STOP:
            code = LEAVE_CODE
        call = Call(mark(f"{kind} {command}", s.a.get("text", "")), f"{kind} {command}", before, [f.raw() if r else None for f, (_, _, r) in zip(fields, shown)], code,
                    [name for name, _, _ in shown],
                    " ".join(v.value for k, v in (s.a.get("options") or {}).items() if k in NAMED and isinstance(v, Str)),
                    " ".join(k if v is None else f"{k}({v.value if isinstance(v, Str) else v.text})" for k, v in (s.a.get("options") or {}).items()
                             if v is None or isinstance(v, (Str, Num))) or s.a.get("text", ""))
        self.log.append(call)
        return signal

    def option(self, s: Stmt, *names: str) -> Any:
        for name in names:
            if s.a["options"].get(name) is not None:
                return s.a["options"][name]
        return None

    def word(self, e: Any) -> str:
        return self.m.text(self.m.value(e)).decode("latin-1").strip()

    # -- answers -----------------------------------------------------------

    def answer(self, s: Stmt, family: str, natural: int, surprises: tuple[int, ...]) -> tuple[int, V.Number]:
        """The response of this command and its formula."""
        m, command = self.m, s.a["command"]
        key = (command.replace(" ", "-"), family, self.counts[command])
        forced = m.faults.get(key)
        code = int(forced) if forced is not None else natural
        number: V.Number = (code, 0)
        if m.symbolic is not None:
            allowed = {natural, *surprises, 0} if forced is not None else {natural, *surprises}
            number = m.symbolic.outside(("answer", *key), code, allowed)
        return code, number

    def finish(self, s: Stmt, code: int, number: V.Number) -> Any:
        """Set RESP and EIBRESP, then decide where control goes."""
        m = self.m
        why: V.Number = (0, 0)
        if code and s.a.get("details"):
            _, why = self.answer(s, "RESP2", 0, s.a["details"])
        for name, value in (("RESP", number), ("RESP2", why)):
            ref = s.a["options"].get(name)
            if ref is not None:
                m.store(value, m.field(ref), False, False)
        m.store(number, m.field(Ref("EIBRESP")), False, False)
        if code == 0 or "RESP" in s.a["options"] or "NOHANDLE" in s.a["options"]:
            return None
        label = self.conditions.get(NAMES.get(code, "ERROR")) or self.conditions.get("ERROR")
        if label is not None:
            return self.jump(label)
        return self.abend("AEI" + chr(ord("A") + code % 26))

    def jump(self, label: Any) -> Any:
        return "label", self.m.labels.index(label.name) + 1, self.m.range_of(label)[0]  # type: ignore[attr-defined]

    def abend(self, code: str) -> Any:
        if self.abend_label is not None:
            label, self.abend_label = self.abend_label, None
            return self.jump(label)
        self.ending = f"abend {code}"
        return STOP

    # -- CICS --------------------------------------------------------------

    def cics(self, s: Stmt, command: str) -> Any:
        method = getattr(self, "c_" + command.lower().replace(" ", "_"), None)
        if method is None and (command in ("GET CONTAINER", "GET COUNTER", "RUN TRANSID", "FETCH CHILD", "FETCH ANY", "RECEIVE") or command.startswith(("INQUIRE", "READQ"))):
            method = self.told
        if method is None and command.split()[0] == "SET" and "POINTER" not in command:
            method = self.c_xctl  # the state of a terminal or a file, out of the program
        if method is None:
            raise NotModelled(f"EXEC CICS {command}")
        surprises = (*SURPRISES.get(command, ()), *s.a.get("codes", ()))
        if command in ("XCTL", "LINK", "INQUIRE PROGRAM", "SEND MAP", "SEND TEXT", "SEND") and not (
                "RESP" in s.a["options"] or "NOHANDLE" in s.a["options"] or self.conditions):
            surprises = ()  # nobody is listening
        key = (command.replace(" ", "-"), "CICS", self.counts[command])
        if key in self.m.faults:
            code, number = self.answer(s, "CICS", 0, surprises)
            if code:
                return self.finish(s, code, number)
        natural = method(s)
        if not isinstance(natural, int):
            return natural
        code, number = self.answer(s, "CICS", natural, surprises)
        signal = self.finish(s, code, number)
        if signal is None and command == "XCTL" and code == 0:
            self.ending = "xctl"
            return STOP
        return signal

    def c_return(self, s: Stmt) -> Any:
        self.ending = "return"
        return STOP

    def c_xctl(self, s: Stmt) -> int:
        return 0

    c_deleteq_ts = c_deleteq_td = c_enq = c_deq = c_delay = c_put_container = c_define_channel = c_inquire_program = c_send_map = c_send_text = c_send = c_syncpoint = c_writeq_td = c_writeq_ts = c_send_control = c_xctl

    def told(self, s: Stmt) -> int:
        """Whatever the command gives back is an input."""
        command = s.a["command"]
        if self.counts[command] > ENDLESS:
            raise StepLimit(f"EXEC CICS {command}{ENDLESS_TEXT}")
        for k, (name, ref, receives) in enumerate(areas(s)):
            if receives and name not in ("RESP", "RESP2", "EIBRESP"):
                f = self.m.field(ref)
                filled = sample(f) if name == "INTO" and f.type.kind == GROUP and command != "RECEIVE" else None
                self.receive(command, self.counts[command], k, f, filled, text=f.type.kind in (GROUP, ALNUM, ALPHA))
        return 0

    def c_fetch_any(self, s: Stmt) -> int:
        """There are as many children to hear from as were started."""
        if self.counts["FETCH ANY"] > self.counts["RUN TRANSID"]:
            return 16
        return self.told(s)

    def c_bif_deedit(self, s: Stmt) -> int:
        """Keep the digits of a field, on the right, with zeros before."""
        f = self.m.field(self.option(s, "FIELD"))
        raw = f.raw()
        if self.m.symbolic is not None and self.m.symbolic.all_digits(f):
            return 0
        text = raw.rstrip(b" \0")
        digits = bytes(c for c in raw if 48 <= c <= 57)
        minus = text.endswith((b"-", b"CR"))
        data = digits[-f.size :].rjust(f.size, b"0")
        if minus and data:
            data = data[:-1] + bytes((data[-1] + 0x40,))
        self.m.put(f, data, None)
        return 0

    def c_handle_aid(self, s: Stmt) -> int:
        self.aids.update(s.a["options"])
        return 0

    def c_link(self, s: Stmt) -> int:
        """What the other program leaves in the area is an input."""
        area = s.a["options"].get("COMMAREA")
        if isinstance(area, Ref):
            f = self.m.field(area)
            name = self.word(s.a["options"]["PROGRAM"]) if s.a["options"].get("PROGRAM") is not None else ""
            self.receive(f"LINK {name}", self.counts["LINK"], 0, f, f.raw())
        return 0

    def c_abend(self, s: Stmt) -> Any:
        code = self.option(s, "ABCODE")
        return self.abend(self.word(code) if code is not None else "")

    def c_handle_abend(self, s: Stmt) -> int:
        self.abend_label = self.option(s, "LABEL")
        return 0

    def c_handle_condition(self, s: Stmt) -> int:
        for name, label in s.a["options"].items():
            self.conditions[name] = label
        return 0

    def c_receive_map(self, s: Stmt) -> int:
        target = self.option(s, "INTO")
        if target is None:
            raise NotModelled("RECEIVE MAP without INTO")
        self.receive("SCREEN", self.counts["RECEIVE MAP"], 0, self.m.field(target), None, text=True)
        key = self.m.field(Ref("EIBAID")).raw()
        label = next((x for name, x in self.aids.items() if AIDS.get(name) == key), self.aids.get("ANYKEY") if key != b"'" else None)
        return 0 if label is None else self.jump(label)

    def c_retrieve(self, s: Stmt) -> int:
        self.receive("RETRIEVE", self.counts["RETRIEVE"], 0, self.m.field(self.option(s, "INTO")), None, text=True)
        return 0

    def receive(self, name: str, n: int, k: int, f: Field, default: bytes | None, text: bool = False) -> None:
        """Storage filled from outside the program."""
        m = self.m
        self.received += f.size
        if self.received > MOST:
            raise StepLimit(f"EXEC {name}{ENDLESS_TEXT}")
        key = (name, n, k)
        data = m.case.replies.get(key)  # type: ignore[attr-defined]
        if data is None:
            data = default if default is not None else bytes(f.size)
        data = data[: f.size].ljust(f.size, b"\0" if text else b" ")
        if name == "SCREEN":
            data = _padded(f, data)
            if key in m.case.replies:  # type: ignore[attr-defined]
                m.case.replies[key] = data  # type: ignore[attr-defined]
        m.defaults[key] = data  # type: ignore[attr-defined]
        m.received[key] = f
        cells = None
        if m.symbolic is not None:
            cells = m.symbolic.input_cells(("reply", *key), data)
            if text:
                lengths = _lengths(f) if name == "SCREEN" else {}
                m.symbolic.typed({k: c for k, c in cells.items() if k not in lengths})
                for at, most in lengths.items():
                    m.symbolic.at_most(cells[at], most)
        m.put(f, data, cells)

    def c_assign(self, s: Stmt) -> int:
        for name, ref in s.a["options"].items():
            if isinstance(ref, Ref) and name != "RESP":
                f = self.m.field(ref)
                self.m.put(f, {"APPLID": b"CICSTEST", "SYSID": b"TEST", "USERID": b"USER"}.get(name, b"")[: f.size].ljust(f.size))
        return 0

    def _seconds(self) -> int:
        return calendar.timegm(time.strptime(self.m.now("DATE YYYYMMDD") + self.m.now("TIME")[:6], "%Y%m%d%H%M%S"))

    def c_asktime(self, s: Stmt) -> int:
        ref = self.option(s, "ABSTIME")
        if ref is not None:
            self.m.store(((self._seconds() + 2208988800) * 1000, 0), self.m.field(ref), False, False)
        return 0

    def c_formattime(self, s: Stmt) -> int:
        m = self.m
        ms = m.integer(self.option(s, "ABSTIME"))
        t = time.gmtime(ms // 1000 - 2208988800)
        options = s.a["options"]

        def separator(name: str, usual: str) -> str:
            if name not in options:
                return ""
            return usual if options[name] is None else m.text(m.value(options[name]), 1).decode("latin-1")[:1]

        d, c = separator("DATESEP", "/"), separator("TIMESEP", ":")
        formats = {"YYYYMMDD": f"%Y{d}%m{d}%d", "MMDDYYYY": f"%m{d}%d{d}%Y", "DDMMYYYY": f"%d{d}%m{d}%Y", "MMDDYY": f"%m{d}%d{d}%y",
                   "YYMMDD": f"%y{d}%m{d}%d", "DDMMYY": f"%d{d}%m{d}%y", "YYDDD": f"%y{d}%j", "YYYYDDD": f"%Y{d}%j",
                   "TIME": f"%H{c}%M{c}%S"}
        for name, ref in options.items():
            if name in formats:
                f = m.field(ref)
                m.put(f, time.strftime(formats[name], t).encode()[: f.size].ljust(f.size))
            elif name == "MILLISECONDS":
                m.store((ms % 1000, 0), m.field(ref), False, False)
        return 0

    # -- files -------------------------------------------------------------

    def dataset(self, s: Stmt) -> tuple[str, Dataset | None]:
        name = self.word(self.option(s, "DATASET", "FILE"))
        return name, self.m.disk.files.get(name)

    def _position(self, data: Dataset, key: bytes) -> int:
        offset, size = data.keys[0]
        return bisect_left([r[offset : offset + size] for r in data.records], key)

    def _key(self, s: Stmt, name: str, data: Dataset) -> bytes:
        """The key asked for; looking it up is a decision of the path."""
        m = self.m
        f = m.field(self.option(s, "RIDFLD"))
        size = min(f.size, data.keys[0][1])
        key = bytes(f.block.data[f.off : f.off + size])
        if m.symbolic is not None:
            m.symbolic.lookup(_View(name, data), f.block, f.off, size, 0, key)
        return key

    def _deliver(self, s: Stmt, record: bytes) -> int:
        m = self.m
        into = self.option(s, "INTO")
        if into is not None:
            f = m.field(into)
            m.put(f, record[: f.size].ljust(f.size), getattr(record, "cells", None))
        return 0

    def c_read(self, s: Stmt) -> int:
        name, data = self.dataset(s)
        if data is None:
            return FILE_NOT_FOUND
        key = self._key(s, name, data)
        offset, _ = data.keys[0]
        for record in data.records:
            if record[offset : offset + len(key)] == key:
                if "UPDATE" in s.a["options"]:
                    self.held[name] = key
                return self._deliver(s, record)
        return 13

    def c_startbr(self, s: Stmt) -> int:
        name, data = self.dataset(s)
        if data is None:
            return FILE_NOT_FOUND
        key = self._key(s, name, data)
        at = self._position(data, key)
        if at >= len(data.records) and key.strip(b"\xff"):
            return 13
        self.browses[name] = Browse(at)
        return 0

    def _browse(self, s: Stmt, forward: bool) -> int:
        name, data = self.dataset(s)
        b = self.browses.get(name)
        if b is None or data is None:
            return 16
        if b.last is None:
            k = b.at if forward or b.at < len(data.records) else len(data.records) - 1
        elif forward == b.forward:
            k = b.last + (1 if forward else -1)
        else:
            k = b.last  # turning round gives the same record again
        if self.m.symbolic is not None:
            self.m.symbolic.browsing(name, max(k, 0), len(data.records), self.m.stmt)
        if not 0 <= k < len(data.records):
            return 20
        b.last, b.forward = k, forward
        record = data.records[k]
        offset, size = data.keys[0]
        f = self.m.field(self.option(s, "RIDFLD"))
        cells = getattr(record, "cells", None) or {}
        self.m.poke(f.block, f.off, bytes(record[offset : offset + min(size, f.size)]),
                    {i: cells[offset + i] for i in range(min(size, f.size)) if offset + i in cells} or None)
        return self._deliver(s, record)

    def c_readnext(self, s: Stmt) -> int:
        return self._browse(s, True)

    def c_readprev(self, s: Stmt) -> int:
        return self._browse(s, False)

    def c_endbr(self, s: Stmt) -> int:
        name, _ = self.dataset(s)
        return 0 if self.browses.pop(name, None) is not None else 16

    def _record(self, s: Stmt, data: Dataset) -> bytes:
        record = self.m.snapshot(self.m.field(self.option(s, "FROM")))
        if data.maximum and len(record) != data.maximum:
            return record[: data.maximum].ljust(data.maximum)
        return record

    def c_write(self, s: Stmt) -> int:
        name, data = self.dataset(s)
        if data is None:
            return FILE_NOT_FOUND
        key = self._key(s, name, data)
        at = self._position(data, key)
        offset, size = data.keys[0]
        if at < len(data.records) and data.records[at][offset : offset + size] == key:
            return 14
        data.records.insert(at, self._record(s, data))
        return 0

    def c_rewrite(self, s: Stmt) -> int:
        name, data = self.dataset(s)
        if data is None:
            return FILE_NOT_FOUND
        key = self.held.pop(name, None)
        if key is None:
            return 16
        at = self._position(data, key)
        data.records[at] = self._record(s, data)
        return 0

    def c_delete(self, s: Stmt) -> int:
        name, data = self.dataset(s)
        if data is None:
            return FILE_NOT_FOUND
        key = self._key(s, name, data) if self.option(s, "RIDFLD") is not None else self.held.pop(name, None)
        if key is None:
            return 16
        at = self._position(data, key)
        offset, size = data.keys[0]
        if at >= len(data.records) or data.records[at][offset : offset + size] != key:
            return 13
        del data.records[at]
        return 0

    # -- SQL ---------------------------------------------------------------

    def sql(self, s: Stmt, command: str) -> Any:
        m = self.m
        verb = command.split()[0]
        if verb == "OPEN":
            for cursor in (command.split()[-1], "NEXT", "FROM", "PRIOR", "FIRST", "LAST"):
                self.rows[cursor] = 0
        elif verb == "FETCH":
            cursor = command.split()[-1]
            key = (command.replace(" ", "-"), "SQL", self.counts[command])
            if self.rows[cursor] >= ROWS and key not in m.faults:  # the data has an end, unless the case says otherwise
                m.faults[key] = m.case.faults[key] = "100"  # type: ignore[attr-defined]
            self.rows[cursor] += 1
        code, number = self.answer(s, "SQL", 0, SQL_CODES.get(command.split()[0], ()))
        if code == 0:
            for k, ref in enumerate(s.a["outputs"]):
                f = m.field(ref)
                self.receive("SQL " + command, self.counts[command], k, f, sample(f))
        m.store(number, m.field(Ref("SQLCODE")), False, False)
        if s.a.get("state"):
            data = SQL_STATES.get(code, b"58004")
            m.put(m.field(Ref("SQLSTATE")), data, m.symbolic.coded(number, data, SQL_STATES) if m.symbolic is not None else None)
        if s.a.get("details"):
            why = self.answer(s, "SQLERRD", 0, s.a["details"])[1] if code < 0 else (0, 0)
            m.store(why, m.field(Ref("SQLERRD", subs=(Num(Decimal(3), 1, 0, "3"),))), False, False)
        return None


    # -- DL/I --------------------------------------------------------------

    def dli(self, s: Stmt, command: str) -> Any:
        """The segment and the status both come from the test case."""
        m, n = self.m, self.counts[command]
        status = m.field(Ref("DIBSTAT"))
        key = ("DLI " + command, n, 99)
        codes = [b"  ", *(c.encode() for c in DLI_CODES.get(command.split()[0], ("AI",)))]
        data = m.case.replies.get(key, codes[0])  # type: ignore[attr-defined]
        m.defaults[key] = data  # type: ignore[attr-defined]
        cells = m.symbolic.one_of(("reply", *key), data, codes) if m.symbolic is not None else None
        m.put(status, data, cells)
        if data == codes[0]:
            for k, ref in enumerate(s.a["outputs"]):
                f = m.field(ref)
                self.receive("DLI " + command, n, k, f, sample(f))
        return None


def sample(f: Field) -> bytes:
    from .explorer import plausible

    if f.type.kind == GROUP and f.item is not None:
        return group_sample(f.item)
    return plausible(f.type, f.size, 1, False, f.item.name if f.item is not None else "")


def group_sample(item: Item) -> bytes:
    from .explorer import _elementary, plausible

    data = bytearray(b" " * item.size)
    for offset, size, t, name in _elementary(item, -item.offset):
        data[offset : offset + size] = plausible(t, size, 1, False, name)
    return bytes(data)


_ = (ALNUM, ALPHA, NEDIT, NUM)
