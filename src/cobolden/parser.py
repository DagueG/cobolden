"""COBOL-85 parser (plus the common IBM and GnuCOBOL extensions).

Hand written recursive descent over the token list of :mod:`cobolden.source`.
What it does not understand is refused with a line number: nothing is skipped
silently, because a statement skipped here would be a wrong test later.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any
from zlib import crc32

from .ast import (
    AddressOf,
    And,
    Bin,
    CondName,
    DataEntry,
    Fig,
    FileEntry,
    Func,
    IsClass,
    IsSign,
    LengthOf,
    Neg,
    Not,
    Num,
    Or,
    Paragraph,
    ProcRef,
    Program,
    Ref,
    Rel,
    Section,
    Sentence,
    Stmt,
    Str,
    Truth,
)
from .source import DOT, NUM, OP, STR, WORD, Preprocessor, Token

VERBS = frozenset(
    ["ACCEPT", "ADD", "ALTER", "CALL", "CANCEL", "CLOSE", "COMPUTE", "CONTINUE", "DELETE", "DISPLAY", "DIVIDE", "ENTER", "ENTRY", "EVALUATE", "EXEC", "EXIT", "GO", "GOBACK", "IF", "INITIALIZE", "INSPECT", "MERGE", "MOVE", "MULTIPLY", "NEXT", "OPEN", "PERFORM", "READ", "RELEASE", "RETURN", "REWRITE", "SEARCH", "SET", "SORT", "START", "STOP", "STRING", "SUBTRACT", "UNSTRING", "WRITE", "USE", "INITIATE", "GENERATE", "TERMINATE", "SUPPRESS", "ENABLE", "DISABLE", "SEND", "RECEIVE", "PURGE", "UNLOCK", "COMMIT", "ROLLBACK", "FREE", "ALLOCATE"]
)
UNSUPPORTED_VERBS = frozenset(
    ["INITIATE", "GENERATE", "TERMINATE", "SUPPRESS", "ENABLE", "DISABLE", "SEND", "RECEIVE", "PURGE", "FREE", "ALLOCATE"]
)

FIGURATIVE = {
    "ZERO": "ZERO", "ZEROS": "ZERO", "ZEROES": "ZERO", "SPACE": "SPACE", "SPACES": "SPACE",
    "HIGH-VALUE": "HIGH-VALUE", "HIGH-VALUES": "HIGH-VALUE", "LOW-VALUE": "LOW-VALUE", "LOW-VALUES": "LOW-VALUE",
    "QUOTE": "QUOTE", "QUOTES": "QUOTE", "NULL": "NULL", "NULLS": "NULL",
}

# Words that can never start an operand. User names cannot be reserved words,
# so this is what ends "MOVE A TO B C D".
RESERVED = VERBS | frozenset(
    ["ADVANCING", "AFTER", "ALSO", "AND", "ASCENDING", "AT", "BEFORE", "BY", "CHARACTERS", "COLLATING", "CONVERTING", "CORR", "CORRESPONDING", "COUNT", "DELIMITED", "DELIMITER", "DEPENDING", "DESCENDING", "DOWN", "DUPLICATES", "ELSE", "END", "END-ACCEPT", "END-ADD", "END-CALL", "END-COMPUTE", "END-DELETE", "END-DISPLAY", "END-DIVIDE", "END-EVALUATE", "END-EXEC", "END-IF", "END-MULTIPLY", "END-OF-PAGE", "END-PERFORM", "END-READ", "END-RETURN", "END-REWRITE", "END-SEARCH", "END-START", "END-STRING", "END-SUBTRACT", "END-UNSTRING", "END-WRITE", "EOP", "EQUAL", "ERROR", "EXCEPTION", "FALSE", "FIRST", "FOR", "FROM", "GIVING", "GREATER", "I-O", "IN", "INITIAL", "INPUT", "INTO", "INVALID", "IS", "KEY", "LEADING", "LESS", "LOCK", "NO", "NOT", "OF", "OFF", "ON", "OR", "OTHER", "OUTPUT", "OVERFLOW", "POINTER", "PROCEDURE", "REFERENCE", "REMAINDER", "REPLACING", "ROUNDED", "RUN", "SECTION", "SENTENCE", "SIZE", "STANDARD", "TALLYING", "TEST", "THAN", "THEN", "THROUGH", "THRU", "TIMES", "TO", "TRAILING", "TRUE", "UNTIL", "UP", "UPON", "USING", "VARYING", "WHEN", "WITH", "EXTEND", "REEL", "UNIT", "RETURNING", "ANY", "SEQUENCE"]
)

# Second word of two-word CICS commands.
CICS_SECOND = {
    "SEND": ("MAP", "TEXT", "CONTROL", "PAGE"), "RECEIVE": ("MAP",), "HANDLE": ("ABEND", "CONDITION", "AID"),
    "IGNORE": ("CONDITION",), "WRITEQ": ("TS", "TD"), "READQ": ("TS", "TD"), "DELETEQ": ("TS", "TD"), "INQUIRE": ("PROGRAM",),
    "BIF": ("DEEDIT",), "GET": ("CONTAINER", "COUNTER", "DCOUNTER"), "PUT": ("CONTAINER",), "MOVE": ("CONTAINER",), "RUN": ("TRANSID",),
    "FETCH": ("CHILD", "ANY"), "DEFINE": ("COUNTER", "DCOUNTER", "CHANNEL"), "QUERY": ("COUNTER", "SECURITY"),
}
RESPONSES = {
    "NORMAL": 0, "ERROR": 1, "RDATT": 2, "EOF": 4, "EODS": 5, "NOTFND": 13, "DUPREC": 14, "DUPKEY": 15, "INVREQ": 16, "IOERR": 17,
    "NOSPACE": 18, "NOTOPEN": 19, "ENDFILE": 20, "ILLOGIC": 21, "LENGERR": 22, "QZERO": 23, "ITEMERR": 26, "PGMIDERR": 27,
    "TRANSIDERR": 28, "ENDDATA": 29, "MAPFAIL": 36, "QIDERR": 44, "QBUSY": 25, "SYSIDERR": 53, "ENQBUSY": 55, "NOTAUTH": 70,
    "DISABLED": 84, "TERMIDERR": 11, "FILENOTFOUND": 12, "DSIDERR": 12, "EXPIRED": 31, "INVMPSZ": 38, "OVERFLOW": 40, "NOSTG": 42, "NOTALLOC": 61,
    "SUPPRESSED": 72, "TERMERR": 81, "ROLLEDBACK": 82, "END": 83, "ALLOCERR": 85, "LOADING": 94, "LOCKED": 100, "RECORDBUSY": 101,
    "CONTAINERERR": 110, "NOTFINISHED": 113, "CHANNELERR": 122, "TIMEDOUT": 124,
}

RELATIONAL_WORDS = frozenset(("EQUAL", "EQUALS", "GREATER", "LESS", "UNEQUAL", "EXCEEDS"))
RELATIONAL_OPS = frozenset(("=", "<", ">", "<=", ">=", "<>"))
NEGATED = {"=": "<>", "<>": "=", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
CLASS_WORDS = frozenset(("NUMERIC", "ALPHABETIC", "ALPHABETIC-LOWER", "ALPHABETIC-UPPER"))
SIGN_WORDS = {"POSITIVE": "POSITIVE", "NEGATIVE": "NEGATIVE", "ZERO": "ZERO", "ZEROS": "ZERO", "ZEROES": "ZERO"}

SPECIAL_REGISTERS = frozenset(
    ("RETURN-CODE", "TALLY", "LINAGE-COUNTER", "DEBUG-ITEM", "SORT-RETURN", "SORT-STATUS", "WHEN-COMPILED")
)

# Values of DFHVALUE. A program compares them with one another and with what a
# command gives back, so the ones not listed only need to be different.
CVDA = {"CLOSED": 19, "OPEN": 18, "ENABLED": 23, "DISABLED": 24, "UCTRAN": 450, "NOUCTRAN": 451, "TRANIDONLY": 452}


def cvda(name: str) -> int:
    return CVDA.get(name) or 1000 + crc32(name.encode()) % 9000


SIZES = {"BINARY-SHORT": "S9(4)", "BINARY-LONG": "S9(9)", "BINARY-DOUBLE": "S9(18)"}  # GnuCOBOL
USAGES = {
    "DISPLAY": "DISPLAY", "COMP": "COMP", "COMPUTATIONAL": "COMP", "BINARY": "COMP",
    "COMP-1": "COMP-1", "COMPUTATIONAL-1": "COMP-1", "COMP-2": "COMP-2", "COMPUTATIONAL-2": "COMP-2",
    "COMP-3": "COMP-3", "COMPUTATIONAL-3": "COMP-3", "PACKED-DECIMAL": "COMP-3",
    "COMP-4": "COMP", "COMPUTATIONAL-4": "COMP", "COMP-5": "COMP-5", "COMPUTATIONAL-5": "COMP-5",
    "INDEX": "INDEX", "POINTER": "POINTER", "PROCEDURE-POINTER": "POINTER", "FUNCTION-POINTER": "POINTER",
}


class ParseError(Exception):
    def __init__(self, message: str, token: Token | None = None):
        self.file, self.line = (token.file, token.line) if token else ("", 0)
        where = f"{self.file}:{self.line}: " if token else ""
        super().__init__(where + message)
        self.message = message


class Unsupported(ParseError):
    """Valid COBOL that this tool does not handle."""


END = Token(DOT, "<end of source>", "", 0)


class Parser:
    ids = count()  # statement numbers, unique across every program of a run

    def __init__(self, tokens: list[Token]):
        self.toks = tokens
        self.i = 0
        self.n = len(tokens)
        self.program: Program = None  # type: ignore[assignment]
        self.conditions: set[str] = set()
        self.listing = 0  # inside a list of subscripts or arguments

    # ------------------------------------------------------------------
    # Token helpers
    # ------------------------------------------------------------------

    @property
    def t(self) -> Token:
        return self.toks[self.i] if self.i < self.n else END

    def peek(self, k: int = 1) -> Token:
        return self.toks[self.i + k] if self.i + k < self.n else END

    def next(self) -> Token:
        t = self.t
        self.i += 1
        return t

    def at(self, *words: str) -> bool:
        t = self.t
        return t.kind == WORD and t.text in words

    def at_op(self, *ops: str) -> bool:
        t = self.t
        return t.kind == OP and t.text in ops

    def accept(self, *words: str) -> str:
        if self.at(*words):
            return self.next().text
        return ""

    def accept_op(self, *ops: str) -> str:
        if self.at_op(*ops):
            return self.next().text
        return ""

    def expect(self, *words: str) -> str:
        got = self.accept(*words)
        if not got:
            raise self.error(f"{' or '.join(words)} expected, found {self.t.text!r}")
        return got

    def expect_op(self, op: str) -> None:
        if not self.accept_op(op):
            raise self.error(f"{op!r} expected, found {self.t.text!r}")

    def dot(self) -> None:
        if self.t.kind != DOT or self.i >= self.n:
            raise self.error(f"period expected, found {self.t.text!r}")
        self.i += 1

    def error(self, message: str) -> ParseError:
        return ParseError(message, self.t if self.i < self.n else (self.toks[-1] if self.toks else None))

    def unsupported(self, message: str) -> Unsupported:
        return Unsupported(message, self.t if self.i < self.n else self.toks[-1])

    def skip_to_dot(self) -> None:
        while self.i < self.n and self.t.kind != DOT:
            self.i += 1

    def name(self) -> str:
        t = self.t
        if t.kind not in (WORD, NUM):
            raise self.error(f"name expected, found {t.text!r}")
        self.i += 1
        return t.text

    # ------------------------------------------------------------------
    # Programs
    # ------------------------------------------------------------------

    def source(self) -> list[Program]:
        programs: list[Program] = []
        while self.i < self.n and self.at("CBL", "PROCESS"):  # compiler options
            while self.i < self.n and not self.at("IDENTIFICATION", "ID", "PROGRAM-ID"):
                self.i += 1
        while self.i < self.n:
            programs.append(self.one_program(None))
        if not programs:
            raise ParseError("no program found")
        return programs

    def one_program(self, parent: Program | None) -> Program:
        outer, outer_conditions = self.program, self.conditions
        start = self.t
        if self.accept("IDENTIFICATION", "ID"):
            self.expect("DIVISION")
            self.dot()
        p = Program("", start.line, start.file, parent=parent)
        self.program = p
        self.conditions = set(outer_conditions) if parent else set()
        if parent:
            p.mnemonics = dict(parent.mnemonics)
            p.classes = dict(parent.classes)
            p.alphabets = dict(parent.alphabets)
            p.symbolic = dict(parent.symbolic)
            p.switches = dict(parent.switches)
            p.switch_names = dict(parent.switch_names)
            p.currency, p.decimal_comma = parent.currency, parent.decimal_comma
        self.expect("PROGRAM-ID")
        if self.t.kind == DOT:
            self.dot()
        p.name = self.next().text.upper()
        self.accept("IS")
        while self.at("COMMON", "INITIAL", "RECURSIVE", "PROGRAM", "AND"):
            word = self.next().text
            p.common |= word == "COMMON"
            p.initial |= word == "INITIAL"
        if not self.at("ENVIRONMENT", "DATA", "PROCEDURE"):  # compilers do without the period
            self.dot()
        if self.at("ENVIRONMENT"):
            self.environment()
        if self.at("DATA"):
            self.data_division()
        if self.at("PROCEDURE"):
            self.procedure_division()
        while self.at("IDENTIFICATION", "ID", "PROGRAM-ID") and not self._program_ended(parent):
            p.nested.append(self.one_program(p))
        if self.at("END") and self.peek().text == "PROGRAM":
            self.i += 2
            ended = self.next().text.upper()
            if ended != p.name:
                raise self.error(f"END PROGRAM {ended} does not match {p.name}")
            self.dot()
        self.program, self.conditions = outer, outer_conditions
        return p

    def _program_ended(self, parent: Program | None) -> bool:
        """A second program without END PROGRAM before it is a sibling."""
        depth, i = 0, self.i
        while i < self.n:
            t = self.toks[i]
            if t.kind == WORD and t.text == "PROGRAM-ID":
                depth += 1
            elif t.kind == WORD and t.text == "PROGRAM" and self.toks[i - 1].text == "END":
                depth -= 1
                if depth < 0:
                    return False
            i += 1
        return True

    # ------------------------------------------------------------------
    # ENVIRONMENT DIVISION
    # ------------------------------------------------------------------

    def environment(self) -> None:
        self.expect("ENVIRONMENT")
        self.expect("DIVISION")
        self.dot()
        while not self.at("DATA", "PROCEDURE", "IDENTIFICATION", "ID", "END") and self.i < self.n:
            if self.accept("CONFIGURATION", "INPUT-OUTPUT"):
                self.expect("SECTION")
                self.dot()
            elif self.accept("SOURCE-COMPUTER"):
                self.dot()
                if not self.at("OBJECT-COMPUTER", "SPECIAL-NAMES", "INPUT-OUTPUT", "DATA", "PROCEDURE"):
                    self.skip_to_dot()
                    self.dot()
            elif self.accept("OBJECT-COMPUTER"):
                self.dot()
                if not self.at("SPECIAL-NAMES", "INPUT-OUTPUT", "DATA", "PROCEDURE", "REPOSITORY"):
                    while self.t.kind != DOT:
                        if self.accept("SEQUENCE"):
                            self.accept("IS")
                            self.program.collating = self.name()
                        else:
                            self.next()
                    self.dot()
            elif self.accept("REPOSITORY"):
                self.dot()
                self.skip_to_dot()
                self.dot()
            elif self.accept("SPECIAL-NAMES"):
                self.dot()
                self.special_names()
            elif self.accept("FILE-CONTROL"):
                self.dot()
                while self.accept("SELECT"):
                    self.select()
            elif self.accept("I-O-CONTROL"):
                self.dot()
                self.io_control()
            elif self.t.kind == DOT:
                self.next()
            else:
                raise self.error(f"unexpected {self.t.text!r} in the ENVIRONMENT DIVISION")

    def special_names(self) -> None:
        p = self.program
        while not self.at("INPUT-OUTPUT", "DATA", "PROCEDURE", "REPOSITORY", "FILE-CONTROL", "IDENTIFICATION", "ID"):
            if self.i >= self.n:
                return
            if self.t.kind == DOT:
                self.next()
                continue
            if self.accept("CURRENCY"):
                self.accept("SIGN")
                self.accept("IS")
                p.currency = self.next().text
            elif self.accept("DECIMAL-POINT"):
                self.accept("IS")
                self.expect("COMMA")
                p.decimal_comma = True
            elif self.accept("CLASS"):
                name = self.name()
                self.accept("IS")
                ranges = []
                while self.t.kind in (STR, NUM) or (self.at(*FIGURATIVE)):
                    low = self.literal()
                    high = low
                    if self.accept("THROUGH", "THRU"):
                        high = self.literal()
                    ranges.append((low, high))
                p.classes[name] = ranges
            elif self.accept("ALPHABET"):
                name = self.name()
                self.accept("IS")
                p.alphabets[name] = self.alphabet()
            elif self.accept("SYMBOLIC"):
                self.accept("CHARACTERS")
                while self.t.kind == WORD and not self.at("CLASS", "ALPHABET", "CURRENCY", "DECIMAL-POINT", "SYMBOLIC"):
                    names = [self.name()]
                    while self.t.kind == WORD and not self.at("IS", "ARE"):
                        names.append(self.name())
                    self.accept("IS", "ARE")
                    for name in names:
                        p.symbolic[name] = int(self.next().text)
                    if self.accept("IN"):
                        alphabet = p.alphabets.get(self.name())
                        if isinstance(alphabet, list):
                            for name in names:
                                p.symbolic[name] = alphabet.index(p.symbolic[name] - 1) + 1
            else:
                device = self.next().text
                number = _switch_number(device)
                if self.accept("IS") or self.t.kind == WORD and not self.at("ON", "OFF"):
                    mnemonic = self.name()
                else:
                    mnemonic = ""
                if mnemonic:
                    p.mnemonics[mnemonic] = device
                    if number:
                        p.switch_names[mnemonic] = number
                while self.at("ON", "OFF"):
                    on = self.next().text == "ON"
                    self.accept("STATUS")
                    self.accept("IS")
                    condition = self.name()
                    p.switches[condition] = (number, on)
                    self.conditions.add(condition)

    def alphabet(self) -> Any:
        if self.at("STANDARD-1", "STANDARD-2", "NATIVE", "ASCII", "EBCDIC"):
            return self.next().text
        order: list[int] = []
        groups: list[list[int]] = []
        while self.t.kind in (STR, NUM) or self.at(*FIGURATIVE):
            first = self._alphabet_chars(self.literal())
            if self.accept("THROUGH", "THRU"):
                last = self._alphabet_chars(self.literal())
                a, b = first[0], last[0]
                chars = list(range(a, b + 1)) if a <= b else list(range(a, b - 1, -1))
                groups += [[c] for c in chars]
                order += chars
            elif self.at("ALSO"):
                same = list(first)
                while self.accept("ALSO"):
                    same += self._alphabet_chars(self.literal())
                groups.append(same)
                order += same
            else:
                groups += [[c] for c in first]
                order += first
        used = set(order)
        groups += [[c] for c in range(256) if c not in used]
        return groups

    def _alphabet_chars(self, literal: Any) -> list[int]:
        if isinstance(literal, Num):
            return [int(literal.value) - 1]
        if isinstance(literal, Fig):
            return [{"SPACE": 32, "ZERO": 48, "QUOTE": 34, "LOW-VALUE": 0, "HIGH-VALUE": 255}[literal.name]]
        return [ord(c) for c in literal.value]

    def select(self) -> None:
        f = FileEntry("", self.t.line)
        f.optional = bool(self.accept("OPTIONAL"))
        if self.at("NOT") and self.peek().text == "OPTIONAL":
            self.i += 2
        f.name = self.name()
        while self.t.kind != DOT:
            if self.accept("ASSIGN"):
                self.accept("TO", "USING")
                self.accept("DYNAMIC", "EXTERNAL")
                self.accept("DISK", "PRINTER", "KEYBOARD", "DISPLAY") if self.peek().kind in (STR, WORD) and not self.peek().text in (
                    "ORGANIZATION", "ACCESS", "FILE", "STATUS", "RECORD", "RESERVE") else None
                f.assign = self.next()
                f.assign = Str(f.assign.text) if f.assign.kind == STR else Ref(f.assign.text)
                while self.t.kind == STR:
                    self.next()
            elif self.accept("ORGANIZATION"):
                self.accept("IS")
            elif self.at("LINE") and self.peek().text == "SEQUENTIAL":
                self.i += 2
                f.organization = "LINE SEQUENTIAL"
            elif self.at("RECORD") and self.peek().text == "BINARY":
                self.i += 2
            elif self.at("SEQUENTIAL", "INDEXED", "RELATIVE") and not (
                self.at("RELATIVE") and self.peek().text in ("KEY", "IS") or self.at("RELATIVE") and self._is_relative_key()
            ):
                f.organization = self.next().text
            elif self.accept("ACCESS"):
                self.accept("MODE")
                self.accept("IS")
                f.access = self.expect("SEQUENTIAL", "RANDOM", "DYNAMIC")
                if self.at("RELATIVE"):
                    self._relative_key(f)
            elif self.at("RELATIVE"):
                self._relative_key(f)
            elif self.accept("ALTERNATE"):
                self.accept("RECORD")
                self.accept("KEY")
                self.accept("IS")
                key = self.reference()
                duplicates = False
                if self.at("WITH") and self.peek().text == "DUPLICATES":
                    self.next()
                if self.accept("DUPLICATES"):
                    duplicates = True
                f.alternate_keys.append((key, duplicates))
            elif self.at("RECORD") and self.peek().text == "DELIMITER":
                self.i += 2
                self.accept("IS")
                self.next()
            elif self.accept("RECORD"):
                self.accept("KEY")
                self.accept("IS")
                f.record_key = self.reference()
                if self.at("WITH") and self.peek().text == "DUPLICATES":
                    self.i += 2
            elif self.accept("FILE", "STATUS"):
                self.accept("STATUS")
                self.accept("IS")
                f.status = self.reference()
                if self.t.kind == WORD and not self.at("ACCESS", "ORGANIZATION", "RECORD", "RESERVE", "ALTERNATE", "RELATIVE",
                                                       "SEQUENTIAL", "INDEXED", "PADDING", "ASSIGN", "LOCK", "SHARING"):
                    self.reference()  # second (VSAM) status
            elif self.accept("RESERVE"):
                self.next()
                self.accept("ALTERNATE")
                self.accept("AREA", "AREAS")
            elif self.accept("PADDING"):
                self.accept("CHARACTER")
                self.accept("IS")
                self.next()
            elif self.accept("LOCK"):
                self.accept("MODE")
                self.accept("IS")
                self.expect("MANUAL", "AUTOMATIC", "EXCLUSIVE")
            else:
                raise self.error(f"unexpected {self.t.text!r} in SELECT")
        self.dot()
        self.program.files[f.name] = f

    def _is_relative_key(self) -> bool:
        nxt = self.peek()
        return nxt.kind == WORD and nxt.text not in (
            "ACCESS", "FILE", "STATUS", "RECORD", "RESERVE", "ALTERNATE", "PADDING", "ASSIGN", "ORGANIZATION", "RELATIVE")

    def _relative_key(self, f: FileEntry) -> None:
        self.expect("RELATIVE")
        self.accept("KEY")
        self.accept("IS")
        f.relative_key = self.reference()

    def io_control(self) -> None:
        group = 0
        while not self.at("DATA", "PROCEDURE", "IDENTIFICATION", "ID"):
            if self.t.kind == DOT:
                self.next()
            elif self.accept("SAME"):
                record = bool(self.accept("RECORD"))
                self.accept("SORT", "SORT-MERGE")
                self.accept("AREA")
                self.accept("FOR")
                group += 1
                while self.t.kind == WORD and self.t.text in self.program.files:
                    entry = self.program.files[self.next().text]
                    if record:
                        entry.same_area = group
            else:
                while self.i < self.n and self.t.kind != DOT and not self.at("SAME"):
                    self.next()

    # ------------------------------------------------------------------
    # DATA DIVISION
    # ------------------------------------------------------------------

    def data_division(self) -> None:
        self.expect("DATA")
        self.expect("DIVISION")
        self.dot()
        while self.i < self.n and not self.at("PROCEDURE", "IDENTIFICATION", "ID", "END", "PROGRAM-ID"):
            if self.at("REPORT", "COMMUNICATION", "SCREEN") and self.peek().text == "SECTION":
                raise self.unsupported(f"{self.t.text} SECTION is not supported")
            section = self.expect("FILE", "WORKING-STORAGE", "LINKAGE", "LOCAL-STORAGE")
            self.expect("SECTION")
            self.dot()
            if section == "FILE":
                while self.at("FD", "SD"):
                    self.file_description()
            else:
                self.program.data += self.records(section)

    def file_description(self) -> None:
        is_sort = self.next().text == "SD"
        name = self.name()
        f = self.program.files.get(name)
        if f is None:
            raise self.error(f"{name} has no SELECT")
        f.is_sort = is_sort
        while self.t.kind != DOT:
            if self.accept("IS"):
                continue
            if self.accept("EXTERNAL"):
                f.external = True
            elif self.accept("GLOBAL"):
                f.is_global = True
            elif self.accept("BLOCK"):
                self.accept("CONTAINS")
                self.next()
                if self.accept("TO"):
                    self.next()
                if not self.accept("CHARACTERS", "RECORDS") and self.peek().text not in ("CONTAINS", "IS", "VARYING"):
                    if self.peek().kind != NUM:
                        self.accept("RECORD")
            elif self.accept("RECORD"):
                self.accept("IS")
                self.accept("CONTAINS")
                if self.accept("VARYING"):
                    self.accept("IN")
                    self.accept("SIZE")
                    low = high = 0
                    self.accept("FROM")
                    if self.t.kind == NUM:
                        low = int(self.next().text)
                    if self.accept("TO"):
                        high = int(self.next().text)
                    self.accept("CHARACTERS")
                    depending = None
                    if self.accept("DEPENDING"):
                        self.accept("ON")
                        depending = self.reference()
                    f.varying = (low, high, depending)
                else:
                    low = high = int(self.next().text)
                    if self.accept("TO"):
                        high = int(self.next().text)
                    self.accept("CHARACTERS")
                    f.record_size = (low, high)
            elif self.accept("LABEL"):
                self.accept("RECORD", "RECORDS")
                self.accept("IS", "ARE")
                self.next()
                while self.t.kind == WORD and self.t.text not in ("VALUE", "DATA", "BLOCK", "RECORD", "LINAGE", "CODE-SET", "RECORDING"):
                    self.next()
            elif self.accept("VALUE"):
                self.accept("OF")
                while self.t.kind != DOT and not self.at("DATA", "BLOCK", "RECORD", "LINAGE", "LABEL", "CODE-SET", "RECORDING"):
                    self.next()
            elif self.accept("DATA"):
                self.expect("RECORD", "RECORDS")
                self.accept("IS", "ARE")
                while self.t.kind == WORD and not self.at("BLOCK", "RECORD", "LINAGE", "LABEL", "CODE-SET", "VALUE", "RECORDING", "IS", "EXTERNAL", "GLOBAL", "REPORT"):
                    self.next()
            elif self.accept("RECORDING"):
                self.accept("MODE")
                self.accept("IS")
                self.next()
            elif self.accept("LINAGE"):
                self.accept("IS")
                lines = self.operand()
                self.accept("LINES")
                footing = top = bottom = None
                while self.at("WITH", "FOOTING", "LINES", "AT", "TOP", "BOTTOM"):
                    if self.accept("FOOTING"):
                        self.accept("AT")
                        footing = self.operand()
                    elif self.accept("TOP"):
                        top = self.operand()
                    elif self.accept("BOTTOM"):
                        bottom = self.operand()
                    else:
                        self.next()
                f.linage = (lines, footing, top, bottom)
            elif self.accept("CODE-SET"):
                self.accept("IS")
                f.code_set = self.name()
            elif self.at("REPORT", "REPORTS"):
                raise self.unsupported("the Report Writer is not supported")
            else:
                raise self.error(f"unexpected {self.t.text!r} in FD {name}")
        self.dot()
        f.records = self.records("FILE")
        for record in f.records:
            record.fd = name
            record.external |= f.external
            record.is_global |= f.is_global
        self.program.data += f.records

    def records(self, section: str) -> list[DataEntry]:
        out: list[DataEntry] = []
        stack: list[DataEntry] = []
        while True:
            if self.at("EXEC") and self.peek().text == "SQL":
                line = self.t.line
                self.i += 2
                body = self.exec_body()
                if self.t.kind == DOT:
                    self.dot()
                self.program.sql.append((line, body))
                continue
            if self.t.kind != NUM or not self.t.text.isdigit():
                return out
            entry = self.data_entry(section)
            if entry.level in (1, 77):
                out.append(entry)
                stack = [entry]
                continue
            if not stack:
                raise ParseError(f"level {entry.level:02} has no group above it", self.toks[self.i - 1])
            if entry.level == 88:
                entry.parent = self._last(stack[0])
                entry.parent.children.append(entry)
                self.conditions.add(entry.name)
                continue
            if entry.level == 66:
                entry.parent = stack[0]
                stack[0].children.append(entry)
                continue
            while stack[-1].level >= entry.level:
                stack.pop()
                if not stack:
                    raise ParseError(f"level {entry.level:02} is not inside a level 01", self.toks[self.i - 1])
            entry.parent = stack[-1]
            stack[-1].children.append(entry)
            stack.append(entry)

    @staticmethod
    def _last(record: DataEntry) -> DataEntry:
        node = record
        while True:
            groups = [c for c in node.children if c.level not in (66, 88)]
            if not groups:
                return node
            node = groups[-1]

    def data_entry(self, section: str) -> DataEntry:
        first = self.next()
        e = DataEntry(int(first.text), "", first.line, first.file, section)
        clauses = ("REDEFINES", "PIC", "PICTURE", "USAGE", "VALUE", "VALUES", "OCCURS", "SIGN", "JUSTIFIED", "JUST", "SYNC",
                   "SYNCHRONIZED", "BLANK", "EXTERNAL", "GLOBAL", "RENAMES", "IS", *USAGES)
        if self.accept("FILLER"):
            pass
        elif self.t.kind in (WORD, NUM) and not (self.at(*clauses)):
            e.name = self.next().text
        while self.t.kind != DOT:
            if self.accept("REDEFINES"):
                e.redefines = self.name()
            elif self.accept("PIC", "PICTURE"):
                self.accept("IS")
                e.pic = self.picture()
            elif self.accept("USAGE"):
                self.accept("IS")
                self._usage_of(e)
            elif self.at(*USAGES, *SIZES):
                self._usage_of(e)
            elif self.accept("VALUE", "VALUES"):
                self.accept("IS", "ARE")
                if e.level == 88:
                    while self.t.kind in (STR, NUM) or self.at(*FIGURATIVE, "ALL") or self.at_op("+", "-") or self._symbolic():
                        low = self.literal()
                        high = None
                        if self.accept("THROUGH", "THRU"):
                            high = self.literal()
                        e.values.append((low, high))
                    if self.at("WHEN", "FALSE"):
                        self.accept("WHEN")
                        self.accept("SET")
                        self.accept("TO")
                        self.expect("FALSE")
                        self.accept("IS")
                        e.false_value = self.literal()
                else:
                    e.value = self.literal()
            elif self.accept("OCCURS"):
                self.occurs(e)
            elif self.accept("SIGN"):
                self.accept("IS")
                self._sign(e)
            elif self.at("LEADING", "TRAILING"):
                self._sign(e)
            elif self.accept("JUSTIFIED", "JUST"):
                self.accept("RIGHT")
                e.justified = True
            elif self.accept("SYNCHRONIZED", "SYNC"):
                self.accept("LEFT", "RIGHT")
                e.synchronized = True
            elif self.accept("BLANK"):
                self.accept("WHEN")
                self.expect("ZERO", "ZEROS", "ZEROES")
                e.blank_zero = True
            elif self.accept("RENAMES"):
                low = self.reference()
                high = self.reference() if self.accept("THROUGH", "THRU") else None
                e.renames = (low, high)
            elif self.accept("EXTERNAL"):
                e.external = True
            elif self.accept("GLOBAL"):
                e.is_global = True
            elif self.accept("IS"):
                pass
            else:
                raise self.error(f"unexpected {self.t.text!r} in a data description")
        self.dot()
        return e

    def _symbolic(self) -> bool:
        return self.t.kind == WORD and self.t.text in self.program.symbolic

    def _usage_of(self, e: DataEntry) -> None:
        if self.at(*SIZES):
            e.pic = SIZES[self.next().text]
            e.pic = e.pic[1:] if self.accept("SIGNED", "UNSIGNED") == "UNSIGNED" else e.pic
            e.usage = "COMP-5"
        else:
            e.usage = self._usage()

    def _usage(self) -> str:
        word = self.next().text
        if word not in USAGES:
            raise self.error(f"USAGE {word} is not supported")
        return USAGES[word]

    def _sign(self, e: DataEntry) -> None:
        e.sign_leading = self.expect("LEADING", "TRAILING") == "LEADING"
        if self.accept("SEPARATE"):
            self.accept("CHARACTER")
            e.sign_separate = True

    def occurs(self, e: DataEntry) -> None:
        e.occurs = e.occurs_min = int(self.next().text)
        if self.accept("TO"):
            e.occurs = int(self.next().text)
        self.accept("TIMES")
        while True:
            if self.accept("DEPENDING"):
                self.accept("ON")
                e.depending = self.reference()
            elif self.at("ASCENDING", "DESCENDING"):
                ascending = self.next().text == "ASCENDING"
                self.accept("KEY")
                self.accept("IS")
                while self.t.kind == WORD and not self.at("INDEXED", "ASCENDING", "DESCENDING", "PIC", "PICTURE", "USAGE", "VALUE",
                                                          "DEPENDING", "SIGN", "SYNC", *USAGES):
                    e.keys.append((ascending, self.reference()))
            elif self.accept("INDEXED"):
                self.accept("BY")
                while self.t.kind == WORD and not self.at("PIC", "PICTURE", "USAGE", "VALUE", "ASCENDING", "DESCENDING", "SIGN",
                                                          "SYNC", "SYNCHRONIZED", "JUST", "JUSTIFIED", "BLANK", "REDEFINES", *USAGES):
                    e.indexes.append(self.name())
            else:
                return

    def picture(self) -> str:
        parts = [self.next().text]
        while self.i < self.n and self.t.glued and self.t.kind != DOT:
            parts.append(self.next().text)
        return "".join(parts)

    # ------------------------------------------------------------------
    # Literals and expressions
    # ------------------------------------------------------------------

    def literal(self) -> Any:
        if self.accept("ALL"):
            value = self.literal()
            value.all = True
            return value
        t = self.t
        sign = ""
        if self.at_op("+", "-"):
            sign = self.next().text
            t = self.t
        if t.kind == NUM or (t.kind == WORD and _float_literal(t.text)):
            return self._number(sign)
        if sign:
            raise self.error("number expected after a sign")
        if t.kind == STR:
            self.next()
            value = t.text
            if self.at_op("&"):
                self.next()
                value += self.literal().value
            return Str(value)
        if t.kind == WORD and t.text in FIGURATIVE:
            self.next()
            return Fig(FIGURATIVE[t.text])
        if self._symbolic():
            return Str(chr(self.program.symbolic[self.next().text] - 1), all=True)
        raise self.error(f"literal expected, found {t.text!r}")

    def _number(self, sign: str = "") -> Num:
        text = self.next().text
        if self.program.decimal_comma and self.at_op(",") and self.t.glued and self.peek().kind == NUM:
            self.next()
            text += "." + self.next().text
        elif self.program.decimal_comma and text.count(".") == 0 and text.startswith(","):
            text = "0." + text[1:]
        if "E" in text:
            exponent = text[text.index("E") + 1 :]
            if not exponent and self.at_op("+", "-"):
                text += self.next().text + self.next().text
        value = Decimal(sign + text)
        plain = text.split("E")[0]
        whole, _, fraction = plain.partition(".")
        return Num(value, max(1, len(whole) + len(fraction)), len(fraction), sign + text)

    def starts_operand(self) -> bool:
        t = self.t
        if self.i >= self.n:
            return False
        if t.kind in (NUM, STR):
            return True
        if t.kind == WORD:
            return t.text not in RESERVED
        return t.kind == OP and t.text in "(+-"

    def starts_reference(self) -> bool:
        t = self.t
        return self.i < self.n and t.kind == WORD and t.text not in RESERVED and t.text not in FIGURATIVE and not (
            t.text == "LENGTH" and self.peek().text == "OF")

    def reference(self) -> Ref:
        t = self.t
        if t.kind not in (WORD, NUM) or (t.kind == WORD and t.text in RESERVED):
            raise self.error(f"identifier expected, found {t.text!r}")
        self.next()
        r = Ref(t.text, line=t.line, file=t.file)
        quals = []
        while self.at("OF", "IN"):
            self.next()
            quals.append(self.name())
        r.quals = tuple(quals)
        if self.at_op("(") and not self.t.comma:
            if not self._is_refmod():
                r.subs = self.subscripts()
            if self.at_op("(") and self._is_refmod():
                r.refmod = self.refmod()
        return r

    def _is_refmod(self) -> bool:
        depth, i = 0, self.i
        while i < self.n:
            t = self.toks[i]
            if t.kind == OP:
                if t.text == "(":
                    depth += 1
                elif t.text == ")":
                    depth -= 1
                    if depth == 0:
                        return False
                elif t.text == ":" and depth == 1:
                    return True
            elif t.kind == DOT:
                return False
            i += 1
        return False

    def subscripts(self) -> tuple[Any, ...]:
        self.expect_op("(")
        out: list[Any] = []
        while not self.at_op(")"):
            if self.accept("ALL"):
                out.append("ALL")
            else:
                out.append(self.list_item())
        self.next()
        return tuple(out)

    def list_item(self) -> Any:
        """One subscript or argument. Without commas, ``I +1`` is two of them
        while ``I + 1`` and ``I+1`` are one."""
        self.listing += 1
        try:
            return self.expression()
        finally:
            self.listing -= 1

    def _next_item(self) -> bool:
        nxt = self.peek()
        return self.listing > 0 and not self.t.glued and nxt.kind == NUM and nxt.glued

    def refmod(self) -> tuple[Any, Any]:
        self.expect_op("(")
        start = self.expression()
        self.expect_op(":")
        length = None if self.at_op(")") else self.expression()
        self.expect_op(")")
        return start, length

    def expression(self) -> Any:
        left = self.term()
        while self.at_op("+", "-") and not self.t.comma and not self._next_item():
            op = self.next().text
            left = Bin(op, left, self.term())
        return left

    def term(self) -> Any:
        left = self.power()
        while self.at_op("*", "/") and not self.t.comma:
            op = self.next().text
            left = Bin(op, left, self.power())
        return left

    def power(self) -> Any:
        left = self.unary()
        while self.at_op("**"):
            self.next()
            left = Bin("**", left, self.unary())
        return left

    def unary(self) -> Any:
        if self.at_op("-", "+"):
            sign = self.next().text
            if self.t.kind == NUM and self.t.glued:
                return self._number(sign)
            value = self.unary()
            return Neg(value) if sign == "-" else value
        return self.primary()

    def primary(self) -> Any:
        t = self.t
        if self.accept_op("("):
            saved, self.listing = self.listing, 0
            value = self.expression()
            self.listing = saved
            self.expect_op(")")
            return value
        if t.kind == OP and t.text == "," and self.program.decimal_comma and self.peek().kind == NUM:
            self.next()
            digits = self.next().text
            return Num(Decimal("0." + digits), len(digits), len(digits), "0." + digits)
        if t.kind in (NUM, STR) or self.at("ALL", *FIGURATIVE) or self._symbolic():
            return self.literal()
        if t.kind == WORD and _float_literal(t.text) and self.peek().glued:
            return self._number()
        if self.accept("FUNCTION"):
            return self.function()
        if self.at("LENGTH") and self.peek().kind in (WORD, STR):
            self.next()
            self.accept("OF")
            return LengthOf(self.primary())
        if self.at("DFHVALUE") and self.peek().text == "(":
            value = cvda(self.peek(2).text)
            self.i += 4
            return Num(Decimal(value), 4, 0, str(value))
        if self.at("DFHRESP") and self.peek().text == "(":
            self.i += 2
            name = self.name()
            self.expect_op(")")
            if name not in RESPONSES:
                raise self.unsupported(f"DFHRESP({name}) is not known")
            return Num(Decimal(RESPONSES[name]), 4, 0, str(RESPONSES[name]))
        if self.at("ADDRESS") and self.peek().text == "OF":
            self.i += 2
            return AddressOf(self.reference())
        return self.reference()

    def function(self) -> Func:
        line = self.t.line
        name = self.next().text
        args: list[Any] = []
        if self.at_op("(") and not self._is_refmod():
            self.next()
            while not self.at_op(")"):
                if self.accept("LEADING", "TRAILING"):
                    args.append(Str(self.toks[self.i - 1].text))
                else:
                    args.append(self.list_item())
            self.next()
        f = Func(name, tuple(args), None, line)
        if self.at_op("(") and self._is_refmod():
            f.refmod = self.refmod()
        return f

    def operand(self) -> Any:
        """A single identifier, literal or function (no arithmetic)."""
        if self.at_op("+", "-"):
            sign = self.next().text
            return self._number(sign)
        if self.at_op("("):
            return self.expression()
        return self.primary()

    def operands(self) -> list[Any]:
        out = [self.operand()]
        while self.starts_operand():
            out.append(self.operand())
        return out

    def references(self) -> list[Ref]:
        out = [self.reference()]
        while self.starts_reference():
            out.append(self.reference())
        return out

    def rounded_references(self) -> list[tuple[Ref, bool]]:
        out = []
        while True:
            r = self.reference()
            out.append((r, bool(self.accept("ROUNDED"))))
            if not self.starts_reference():
                return out

    # ------------------------------------------------------------------
    # Conditions
    # ------------------------------------------------------------------

    def condition(self) -> Any:
        return self._or([None, None])

    # ``carry`` holds the subject and operator an abbreviated relation reuses.

    def _or(self, carry: list[Any]) -> Any:
        left = self._and(carry)
        while self.accept("OR"):
            left = Or(left, self._and(carry))
        return left

    def _and(self, carry: list[Any]) -> Any:
        left = self._not(carry)
        while self.accept("AND"):
            left = And(left, self._not(carry))
        return left

    def _not(self, carry: list[Any]) -> Any:
        if self.at("NOT") and not (carry[0] is not None and self._relational_at(1)):
            self.next()
            return Not(self._not(carry))
        return self._simple(carry)

    def _relational_at(self, k: int) -> bool:
        for word in ("IS", "ARE", "NOT"):
            if self.peek(k).kind == WORD and self.peek(k).text == word:
                k += 1
        t = self.peek(k)
        return (t.kind == WORD and t.text in RELATIONAL_WORDS) or (t.kind == OP and t.text in RELATIONAL_OPS)

    def _simple(self, carry: list[Any]) -> Any:
        if carry[0] is not None and self._relational_at(0):
            op = self.relational()
            return self._relation(carry[0], op, carry)
        if self.at("TRUE", "FALSE"):
            return Truth(self.next().text == "TRUE")
        if self.at_op("("):
            start = self.i
            try:
                self.next()
                inner = self._or(list(carry))
                self.expect_op(")")
                if not self._continues_expression():
                    return inner
            except Unsupported:
                raise
            except ParseError:
                pass
            self.i = start
        start = self.i
        if self.t.kind == WORD and self.t.text in self.conditions:
            r = self.reference()
            if not self._continues_expression():
                return CondName(r)
            self.i = start
        left = self.expression()
        saved = self.i
        self.accept("IS", "ARE")
        negated = bool(self.accept("NOT"))
        if self.at(*CLASS_WORDS) or (self.t.kind == WORD and self.t.text in self.program.classes):
            return IsClass(left, self.next().text, negated)
        if self.at(*SIGN_WORDS):
            return IsSign(left, SIGN_WORDS[self.next().text], negated)
        self.i = saved
        if self._relational_at(0):
            op = self.relational()
            return self._relation(left, op, carry)
        if carry[0] is not None and carry[1] is not None:
            return Rel(carry[1], carry[0], left)
        raise self.error(f"condition expected, found {self.t.text!r}")

    def _relation(self, left: Any, op: str, carry: list[Any]) -> Any:
        carry[0], carry[1] = left, op
        if self.at_op("("):
            # A = (B OR C): parentheses around abbreviated operands
            start = self.i
            try:
                right = self.expression()
                return Rel(op, left, right)
            except ParseError:
                self.i = start
                self.next()
                inner = self._or([left, op])
                self.expect_op(")")
                return inner
        return Rel(op, left, self.expression())

    def _continues_expression(self) -> bool:
        t = self.t
        if t.kind == OP:
            return t.text in ("+", "-", "*", "/", "**") or t.text in RELATIONAL_OPS
        if t.kind != WORD:
            return False
        if t.text in ("IS", "ARE") or t.text in RELATIONAL_WORDS or t.text in CLASS_WORDS or t.text in SIGN_WORDS:
            return True
        if t.text == "NOT":
            nxt = self.peek()
            return self._relational_at(1) or nxt.text in CLASS_WORDS or nxt.text in SIGN_WORDS or nxt.text in self.program.classes
        return t.text in self.program.classes

    def relational(self) -> str:
        self.accept("IS", "ARE")
        negated = bool(self.accept("NOT"))
        if self.t.kind == OP:
            op = self.next().text
            if op in "<>" and self.at_op("="):
                self.next()
                op += "="
        else:
            word = self.next().text
            if word in ("EQUAL", "EQUALS"):
                op = "="
                self.accept("TO")
            elif word == "UNEQUAL":
                op = "<>"
                self.accept("TO")
            else:
                op = "<" if word == "LESS" else ">"
                self.accept("THAN")
                if self.at("OR") and self.peek().text == "EQUAL":
                    self.i += 2
                    self.accept("TO")
                    op += "="
        return NEGATED[op] if negated else op

    # ------------------------------------------------------------------
    # PROCEDURE DIVISION
    # ------------------------------------------------------------------

    def procedure_division(self) -> None:
        p = self.program
        self.expect("PROCEDURE")
        self.expect("DIVISION")
        if self.accept("USING"):
            mode = "REFERENCE"
            while self.t.kind == WORD and not self.at("RETURNING"):
                if self.accept("BY"):
                    continue
                if self.at("REFERENCE", "VALUE"):
                    mode = self.next().text
                    continue
                p.using.append((mode, self.name()))
        if self.accept("RETURNING", "GIVING"):
            p.returning = self.name()
        self.dot()
        declaratives = False
        if self.accept("DECLARATIVES"):
            self.dot()
            declaratives = True
        section = ""
        current: Paragraph | None = None

        def paragraph(name: str, token: Token) -> Paragraph:
            entry = Paragraph(name, token.line, token.file, section, index=len(p.paragraphs))
            p.paragraphs.append(entry)
            if p.sections:
                p.sections[-1].last = entry.index
            return entry

        while self.i < self.n:
            t = self.t
            if t.kind == DOT:
                self.next()
                continue
            if self.at("END"):
                if self.peek().text == "DECLARATIVES":
                    self.i += 2
                    self.dot()
                    declaratives, section, current = False, "", None
                    p.sections.append(Section("", t.line, len(p.paragraphs)))
                    continue
                if self.peek().text == "PROGRAM":
                    break
            if self.at("IDENTIFICATION", "ID") and self.peek().text == "DIVISION":
                break
            if t.kind in (WORD, NUM) and self.peek().text == "SECTION" and self.peek().kind == WORD and t.text not in ("EXIT",):
                name = self.name()
                self.next()
                segment = int(self.next().text) if self.t.kind == NUM else 0
                self.dot()
                section = name
                entry = Section(name, t.line, len(p.paragraphs), declarative=declaratives, segment=segment)
                p.sections.append(entry)
                current = paragraph("", t)
                if declaratives and self.at("USE"):
                    entry.use = self.use()
                continue
            if t.kind in (WORD, NUM) and self.peek().kind == DOT and not (t.kind == WORD and t.text in VERBS):
                name = self.name()
                self.dot()
                current = paragraph(name, t)
                continue
            if current is None:
                current = paragraph("", t)
            body = self.statements()
            if not body:
                raise self.error(f"statement expected, found {self.t.text!r}")
            if self.i < self.n and self.t.kind == DOT:
                self.dot()
            elif self.i < self.n and not self.at("END", "IDENTIFICATION", "ID"):
                raise self.error(f"unexpected {self.t.text!r}")
            current.sentences.append(Sentence(body))

    def use(self) -> dict[str, Any]:
        self.expect("USE")
        out: dict[str, Any] = {"global": bool(self.accept("GLOBAL"))}
        if self.accept("BEFORE"):
            raise self.unsupported("USE BEFORE REPORTING is not supported")
        if self.accept("FOR") or self.at("DEBUGGING"):
            self.accept("DEBUGGING")
            self.accept("ON")
            names: list[Any] = []
            while self.t.kind != DOT:
                if self.accept("ALL"):
                    if self.accept("PROCEDURES"):
                        names.append(("PROCEDURES", None))
                    else:
                        self.accept("REFERENCES")
                        self.accept("OF")
                        names.append(("REFERENCES", self.reference()))
                else:
                    names.append(("NAME", self.reference()))
            out["debugging"] = names
        else:
            self.accept("AFTER")
            self.accept("STANDARD")
            self.expect("EXCEPTION", "ERROR")
            self.expect("PROCEDURE")
            self.accept("ON")
            targets = [self.next().text]
            while self.t.kind == WORD:
                targets.append(self.next().text)
            out["files"] = targets
        self.dot()
        return out

    def statements(self) -> list[Stmt]:
        out: list[Stmt] = []
        while self.t.kind == WORD and self.t.text in VERBS and self.i < self.n:
            if self.at("NEXT") and self.peek().text != "SENTENCE":
                break
            out.append(self.statement())
        return out

    def statement(self) -> Stmt:
        first = self.i
        t = self.next()
        if t.text in UNSUPPORTED_VERBS:
            raise Unsupported(f"{t.text} is not supported", t)
        s = Stmt(t.text, t.line, t.file, id=next(self.ids))
        method: Callable[[dict[str, Any]], None] | None = getattr(self, "s_" + t.text.lower(), None)
        if method is None:
            raise Unsupported(f"{t.text} is not supported", t)
        method(s.a)
        s.span = first, self.i
        return s

    def body(self) -> list[Stmt]:
        """An imperative statement list inside a phrase; never empty."""
        out = self.statements()
        if not out:
            raise self.error(f"statement expected, found {self.t.text!r}")
        return out

    def phrases(self, a: dict[str, Any], *kinds: str) -> None:
        """Parse any of SIZE, END, INVALID, OVERFLOW, EXCEPTION, EOP phrases
        in positive and NOT form. Results go to ``on`` and ``not_on``."""
        a["on"] = a["not_on"] = None
        a["on_kind"] = ""
        while True:
            start = self.i
            negated = bool(self.accept("NOT"))
            self.accept("ON", "AT", "WITH")
            kind = ""
            if "SIZE" in kinds and self.at("SIZE") and self.peek().text == "ERROR":
                self.i += 2
                kind = "SIZE"
            elif "END" in kinds and self.at("END") and self.peek().text not in ("PROGRAM", "DECLARATIVES"):
                self.next()
                kind = "END"
            elif "INVALID" in kinds and self.at("INVALID"):
                self.next()
                self.accept("KEY")
                kind = "INVALID"
            elif "OVERFLOW" in kinds and self.at("OVERFLOW"):
                self.next()
                kind = "OVERFLOW"
            elif "EXCEPTION" in kinds and self.at("EXCEPTION"):
                self.next()
                kind = "EXCEPTION"
            elif "EOP" in kinds and self.at("END-OF-PAGE", "EOP"):
                self.next()
                kind = "EOP"
            if not kind:
                self.i = start
                return
            a["not_on" if negated else "on"] = self.body()
            a["on_kind"] = kind

    # -- statements ----------------------------------------------------

    def s_accept(self, a: dict[str, Any]) -> None:
        a["target"] = self.reference()
        a["source"] = ""
        if self.accept("FROM"):
            t = self.next()
            a["source"] = t.text
            if t.text in ("DATE", "DAY") and self.at("YYYYMMDD", "YYYYDDD"):
                a["source"] = t.text + " " + self.next().text
        self.phrases(a, "EXCEPTION")
        self.accept("END-ACCEPT")

    def s_add(self, a: dict[str, Any]) -> None:
        if self.accept("CORRESPONDING", "CORR"):
            a["corr"] = True
            a["from"] = [self.reference()]
            self.expect("TO")
            a["to"] = [(self.reference(), bool(self.accept("ROUNDED")))]
            a["giving"] = None
        else:
            a["corr"] = False
            a["from"] = self.operands()
            a["to"], a["giving"] = None, None
            if self.accept("TO"):
                if self.starts_reference():
                    a["to"] = self.rounded_references()
                else:
                    a["to"] = [(self.operand(), False)]
            if self.accept("GIVING"):
                a["giving"] = self.rounded_references()
        self.phrases(a, "SIZE")
        self.accept("END-ADD")

    def s_subtract(self, a: dict[str, Any]) -> None:
        a["giving"] = None
        if self.accept("CORRESPONDING", "CORR"):
            a["corr"] = True
            a["from"] = [self.reference()]
            self.expect("FROM")
            a["to"] = [(self.reference(), bool(self.accept("ROUNDED")))]
        else:
            a["corr"] = False
            a["from"] = self.operands()
            self.expect("FROM")
            a["to"] = self.rounded_references() if self.starts_reference() else [(self.operand(), False)]
            if self.accept("GIVING"):
                a["giving"] = self.rounded_references()
        self.phrases(a, "SIZE")
        self.accept("END-SUBTRACT")

    def s_multiply(self, a: dict[str, Any]) -> None:
        a["left"] = self.operand()
        self.expect("BY")
        a["to"] = self.rounded_references() if self.starts_reference() else [(self.operand(), False)]
        a["giving"] = self.rounded_references() if self.accept("GIVING") else None
        self.phrases(a, "SIZE")
        self.accept("END-MULTIPLY")

    def s_divide(self, a: dict[str, Any]) -> None:
        a["left"] = self.operand()
        a["mode"] = self.expect("INTO", "BY")
        a["to"] = self.rounded_references() if self.starts_reference() else [(self.operand(), False)]
        a["giving"] = self.rounded_references() if self.accept("GIVING") else None
        a["remainder"] = self.reference() if self.accept("REMAINDER") else None
        self.phrases(a, "SIZE")
        self.accept("END-DIVIDE")

    def s_compute(self, a: dict[str, Any]) -> None:
        a["to"] = self.rounded_references()
        if not self.accept_op("="):
            self.expect("EQUAL", "EQUALS")
            self.accept("TO")
        a["value"] = self.expression()
        self.phrases(a, "SIZE")
        self.accept("END-COMPUTE")

    def s_alter(self, a: dict[str, Any]) -> None:
        a["pairs"] = []
        while self.t.kind in (WORD, NUM) and not (self.t.kind == WORD and self.t.text in VERBS):
            source = self.procedure()
            self.expect("TO")
            if self.accept("PROCEED"):
                self.expect("TO")
            a["pairs"].append((source, self.procedure()))

    def procedure(self) -> ProcRef:
        line = self.t.line
        name = self.name()
        section = self.name() if self.accept("OF", "IN") else ""
        return ProcRef(name, section, line)

    def s_call(self, a: dict[str, Any]) -> None:
        a["program"] = self.operand()
        a["using"] = []
        a["returning"] = None
        if self.accept("USING"):
            mode = "REFERENCE"
            while True:
                if self.accept("BY"):
                    continue
                if self.at("REFERENCE", "CONTENT", "VALUE"):
                    mode = self.next().text
                    continue
                if self.accept("OMITTED"):
                    a["using"].append((mode, None))
                    continue
                if not self.starts_operand():
                    break
                a["using"].append((mode, self.operand()))
        if self.accept("RETURNING", "GIVING"):
            a["returning"] = self.reference()
        self.phrases(a, "OVERFLOW", "EXCEPTION")
        self.accept("END-CALL")

    def s_cancel(self, a: dict[str, Any]) -> None:
        a["programs"] = self.operands()

    def s_close(self, a: dict[str, Any]) -> None:
        a["files"] = []
        while self.t.kind == WORD and self.t.text in self._files():
            name = self.next().text
            option = ""
            if self.accept("REEL", "UNIT"):
                option = "REEL"
                self.accept("FOR")
                self.accept("REMOVAL")
            if self.accept("WITH") or self.at("NO", "LOCK"):
                if self.accept("NO"):
                    self.expect("REWIND")
                elif self.accept("LOCK"):
                    option = "LOCK"
            a["files"].append((name, option))
        if not a["files"]:
            raise self.error(f"{self.t.text} is not a file")

    def _files(self) -> set[str]:
        out: set[str] = set()
        p: Program | None = self.program
        while p:
            out |= set(p.files)
            p = p.parent
        return out

    def s_continue(self, a: dict[str, Any]) -> None:
        pass

    def s_delete(self, a: dict[str, Any]) -> None:
        self.accept("FILE")
        a["file"] = self.name()
        self.accept("RECORD")
        self.phrases(a, "INVALID")
        self.accept("END-DELETE")

    def s_display(self, a: dict[str, Any]) -> None:
        a["items"] = self.operands()
        a["upon"] = self.name() if self.accept("UPON") else ""
        a["advancing"] = True
        if self.at("WITH", "NO"):
            self.accept("WITH")
            self.expect("NO")
            self.accept("ADVANCING")
            a["advancing"] = False
        if not a["upon"] and self.accept("UPON"):
            a["upon"] = self.name()
        self.accept("END-DISPLAY")

    def s_enter(self, a: dict[str, Any]) -> None:
        self.skip_to_dot()

    def s_entry(self, a: dict[str, Any]) -> None:
        a["name"] = self.operand()
        a["using"] = []
        if self.accept("USING"):
            while self.starts_reference():
                a["using"].append(self.name())

    def s_evaluate(self, a: dict[str, Any]) -> None:
        subjects = [self._subject()]
        while self.accept("ALSO"):
            subjects.append(self._subject())
        a["subjects"] = subjects
        a["whens"] = []
        a["other"] = None
        while self.at("WHEN"):
            tests = []
            line = self.t.line
            while self.accept("WHEN"):
                if self.accept("OTHER"):
                    tests = None
                    break
                row = [self._object(subjects[0])]
                k = 1
                while self.accept("ALSO"):
                    if k >= len(subjects):
                        raise self.error("more WHEN objects than EVALUATE subjects")
                    row.append(self._object(subjects[k]))
                    k += 1
                if k != len(subjects):
                    raise self.error("fewer WHEN objects than EVALUATE subjects")
                tests.append(row)
            body = self.statements()
            if tests is None:
                a["other"] = body
                a["other_line"] = line
                break
            a["whens"].append((line, tests, body))
        self.accept("END-EVALUATE")

    def _subject(self) -> Any:
        if self.at("TRUE", "FALSE"):
            return Truth(self.next().text == "TRUE")
        start = self.i
        try:
            value = self.expression()
            if self.at("ALSO", "WHEN"):
                if isinstance(value, Ref) and value.name in self.conditions and not value.refmod:
                    return CondName(value)
                return value
        except ParseError:
            pass
        self.i = start
        return self.condition()

    def _object(self, subject: Any) -> Any:
        if self.accept("ANY"):
            return ("any",)
        if isinstance(subject, (Truth, CondName, Rel, IsClass, IsSign, Not, And, Or)):
            return ("cond", self.condition())
        negated = bool(self.accept("NOT"))
        low = self.expression()
        high = self.expression() if self.accept("THROUGH", "THRU") else None
        return ("value", negated, low, high)

    def s_exec(self, a: dict[str, Any]) -> None:
        a["kind"] = self.next().text
        start = self.i
        a["tokens"] = self.exec_body()
        end = self.i
        a["number"] = next(self.ids)
        if a["kind"] == "CICS":
            self.i = start
            self._cics(a)
            self.i = end
        elif a["kind"] == "SQL":
            self.i = start
            self._sql(a)
            self.i = end
        elif a["kind"] == "DLI":
            self.i = start
            self._dli(a)
            self.i = end
        else:
            raise self.unsupported(f"EXEC {a['kind']} is not supported")

    def _cics(self, a: dict[str, Any]) -> None:
        """``COMMAND option(value) option`` with COBOL values."""
        words: list[str] = []
        options: dict[str, Any] = {}
        while not self.at("END-EXEC"):
            name = self.name()
            value = None
            if self.at_op("("):
                self.next()
                if name == "LABEL" or words[:2] == ["HANDLE", "CONDITION"] or words[:2] == ["HANDLE", "AID"]:
                    value = self.procedure()
                else:
                    value = self.expression()
                self.expect_op(")")
            if not options and value is None and len(words) < 2 and (not words or name in CICS_SECOND.get(words[0], ())):
                words.append(name)
                continue
            if not options and words and len(words) < 2 and (name in CICS_SECOND.get(words[0], ()) or words[0] == "INQUIRE"):
                words.append(name)
            options[name] = value
        a["command"], a["options"] = " ".join(words), options
        screen = options.get("MAP")
        if isinstance(screen, Str):  # the symbolic map is implied by its name
            name = screen.value.strip()
            if a["command"] == "RECEIVE MAP" and "INTO" not in options:
                options["INTO"] = Ref(name + "I")
            elif a["command"] == "SEND MAP" and "FROM" not in options and "MAPONLY" not in options:
                options["FROM"] = Ref(name + "O")

    def _dli(self, a: dict[str, Any]) -> None:
        """``FUNCTION USING PCB(n) SEGMENT(name) INTO(area) WHERE(...)``."""
        words = [self.name()]
        inputs: list[Ref] = []
        outputs: list[Ref] = []
        while not self.at("END-EXEC"):
            option = self.next()
            if not self.at_op("("):
                continue
            self.next()
            if option.text in ("INTO", "FROM", "ID"):
                value = self.expression()
                if isinstance(value, Ref):
                    (outputs if option.text == "INTO" else inputs).append(value)
            elif option.text == "WHERE":
                depth = 1
                while depth:  # FIELD = REFERENCE AND ...
                    t = self.next()
                    depth += (t.text == "(") - (t.text == ")") if t.kind == OP else 0
                    if t.kind == OP and t.text in ("=", "<", ">", "<=", ">=", "<>") and self.t.kind == WORD:
                        inputs.append(self.reference())
                continue
            else:
                if option.text == "SEGMENT" and self.t.kind == WORD:
                    words.append(self.t.text)
                depth = 0
                while depth or not self.at_op(")"):
                    t = self.next()
                    depth += (t.text == "(") - (t.text == ")") if t.kind == OP else 0
            self.expect_op(")")
        a["command"], a["inputs"], a["outputs"] = " ".join(words), inputs, outputs

    def _sql(self, a: dict[str, Any]) -> None:
        """Only the shape of a statement matters: what goes in, what comes
        out. ``:NAME`` is a host variable, after INTO it receives."""
        words: list[str] = []
        inputs: list[Ref] = []
        outputs: list[Ref] = []
        into = False
        while not self.at("END-EXEC"):
            t = self.next()
            if t.kind == OP and t.text == ":" and self.t.kind == WORD:
                line = self.t.line
                names = [self.next().text]
                while self.at_op(".") and self.peek().kind == WORD:
                    self.next()
                    names.append(self.next().text)
                (outputs if into else inputs).append(Ref(names[-1], tuple(reversed(names[:-1])), line=line, file=t.file))
                continue
            if t.kind == WORD:
                words.append(t.text)
                if t.text == "INTO" and words[0] != "INSERT":
                    into = True
                elif t.text in ("FROM", "WHERE", "USING"):
                    into = False
        a["command"] = " ".join(words[:2]) if words[0] in ("OPEN", "CLOSE", "FETCH", "DECLARE") else words[0]
        a["inputs"], a["outputs"] = inputs, outputs

    def exec_body(self) -> list[Token]:
        out = []
        while not self.at("END-EXEC"):
            if self.i >= self.n:
                raise self.error("END-EXEC is missing")
            out.append(self.next())
        self.next()
        return out

    def s_exit(self, a: dict[str, Any]) -> None:
        a["what"] = self.accept("PROGRAM", "PERFORM", "PARAGRAPH", "SECTION")
        a["cycle"] = bool(self.accept("CYCLE")) if a["what"] == "PERFORM" else False

    def s_go(self, a: dict[str, Any]) -> None:
        self.accept("TO")
        a["targets"] = []
        a["depending"] = None
        while self.t.kind in (WORD, NUM) and not (self.t.kind == WORD and self.t.text in RESERVED):
            a["targets"].append(self.procedure())
        if self.accept("DEPENDING"):
            self.accept("ON")
            a["depending"] = self.reference()

    def s_goback(self, a: dict[str, Any]) -> None:
        pass

    def s_if(self, a: dict[str, Any]) -> None:
        a["cond"] = self.condition()
        self.accept("THEN")
        a["then"] = self.statements()
        a["else"] = None
        if self.accept("ELSE"):
            a["else"] = self.statements()
        self.accept("END-IF")

    def s_initialize(self, a: dict[str, Any]) -> None:
        a["targets"] = self.references()
        a["replacing"] = []
        if self.accept("WITH"):
            self.expect("FILLER")
        if self.accept("REPLACING"):
            while self.at("ALPHABETIC", "ALPHANUMERIC", "NUMERIC", "ALPHANUMERIC-EDITED", "NUMERIC-EDITED"):
                kind = self.next().text
                self.accept("DATA")
                self.expect("BY")
                a["replacing"].append((kind, self.operand()))

    def s_inspect(self, a: dict[str, Any]) -> None:
        a["target"] = self.operand()
        a["tallying"], a["replacing"], a["converting"] = [], [], None
        if self.accept("TALLYING"):
            while self.starts_reference():
                counter = self.reference()
                self.expect("FOR")
                clauses = []
                while self.at("CHARACTERS", "ALL", "LEADING", "TRAILING"):
                    kind = self.next().text
                    while True:
                        what = None if kind == "CHARACTERS" else self.operand()
                        clauses.append((kind, what, self._before_after()))
                        if kind == "CHARACTERS" or self.at("ALL") or not self.starts_operand():
                            break
                        # ``counter FOR`` starts the next group
                        save = self.i
                        try:
                            self.reference()
                            nxt = self.at("FOR")
                        except ParseError:
                            nxt = False
                        self.i = save
                        if nxt:
                            break
                a["tallying"].append((counter, clauses))
        if self.accept("REPLACING"):
            while self.at("CHARACTERS", "ALL", "LEADING", "FIRST", "TRAILING"):
                kind = self.next().text
                while True:
                    what = None if kind == "CHARACTERS" else self.operand()
                    self.expect("BY")
                    by = self.operand()
                    a["replacing"].append((kind, what, by, self._before_after()))
                    if kind == "CHARACTERS" or self.at("ALL") or not self.starts_operand():
                        break
        if self.accept("CONVERTING"):
            old = self.operand()
            self.expect("TO")
            new = self.operand()
            a["converting"] = (old, new, self._before_after())

    def _before_after(self) -> list[tuple[str, Any]]:
        out = []
        while self.at("BEFORE", "AFTER"):
            kind = self.next().text
            self.accept("INITIAL")
            out.append((kind, self.operand()))
        return out

    def s_move(self, a: dict[str, Any]) -> None:
        a["corr"] = bool(self.accept("CORRESPONDING", "CORR"))
        a["value"] = self.operand()
        self.expect("TO")
        a["targets"] = self.references()

    def s_next(self, a: dict[str, Any]) -> None:
        self.expect("SENTENCE")

    def s_open(self, a: dict[str, Any]) -> None:
        a["files"] = []
        while self.at("INPUT", "OUTPUT", "I-O", "EXTEND"):
            mode = self.next().text
            while self.t.kind == WORD and self.t.text in self._files():
                name = self.next().text
                if self.accept("REVERSED"):
                    raise self.unsupported("OPEN REVERSED is not supported")
                if self.at("WITH", "NO"):
                    self.accept("WITH")
                    if self.accept("NO"):
                        self.expect("REWIND")
                    else:
                        self.expect("LOCK")
                a["files"].append((mode, name))
        if not a["files"]:
            raise self.error(f"{self.t.text} is not a file")

    def s_perform(self, a: dict[str, Any]) -> None:
        a["target"] = a["thru"] = None
        a["body"] = None
        a["times"] = a["until"] = None
        a["varying"] = []
        a["test_after"] = False
        a["forever"] = False
        inline = self.at("VARYING", "UNTIL", "WITH", "TEST") or (self.t.kind == WORD and self.t.text in VERBS)
        if not inline:
            # PERFORM n TIMES ... or PERFORM procedure
            save = self.i
            if self.t.kind == NUM and self.peek().text == "TIMES":
                inline = True
            else:
                try:
                    self.operand()
                    inline = self.at("TIMES")
                except ParseError:
                    inline = False
                self.i = save
        if not inline:
            a["target"] = self.procedure()
            if self.accept("THROUGH", "THRU"):
                a["thru"] = self.procedure()
        if self.starts_operand() and not self.at("VARYING", "UNTIL", "WITH", "TEST"):
            a["times"] = self.operand()
            self.expect("TIMES")
        elif self.at("WITH", "TEST", "VARYING", "UNTIL"):
            self.accept("WITH")
            if self.accept("TEST"):
                a["test_after"] = self.expect("BEFORE", "AFTER") == "AFTER"
            if self.accept("VARYING"):
                while True:
                    ref = self.reference()
                    self.expect("FROM")
                    start = self.operand()
                    self.expect("BY")
                    step = self.operand()
                    self.expect("UNTIL")
                    a["varying"].append((ref, start, step, self.condition()))
                    if not self.accept("AFTER"):
                        break
            elif self.accept("UNTIL"):
                if self.accept("EXIT"):
                    a["forever"] = True
                else:
                    a["until"] = self.condition()
        if inline:
            a["body"] = self.statements()
            self.expect("END-PERFORM")

    def s_read(self, a: dict[str, Any]) -> None:
        a["file"] = self.name()
        a["direction"] = ""
        if self.at("NEXT", "PREVIOUS"):
            a["direction"] = self.next().text
        self.accept("RECORD")
        a["into"] = self.reference() if self.accept("INTO") else None
        if self.at("WITH") and self.peek().text in ("LOCK", "NO", "KEPT"):
            self.next()
            self.accept("NO", "KEPT")
            self.expect("LOCK")
        a["key"] = None
        if self.accept("KEY"):
            self.accept("IS")
            a["key"] = self.reference()
        self.phrases(a, "END", "INVALID")
        self.accept("END-READ")

    def s_release(self, a: dict[str, Any]) -> None:
        a["record"] = self.reference()
        a["from"] = self.operand() if self.accept("FROM") else None

    def s_return(self, a: dict[str, Any]) -> None:
        a["file"] = self.name()
        self.accept("RECORD")
        a["into"] = self.reference() if self.accept("INTO") else None
        self.phrases(a, "END")
        self.accept("END-RETURN")

    def s_rewrite(self, a: dict[str, Any]) -> None:
        a["record"] = self.reference()
        a["from"] = self.operand() if self.accept("FROM") else None
        self.phrases(a, "INVALID")
        self.accept("END-REWRITE")

    def s_search(self, a: dict[str, Any]) -> None:
        a["all"] = bool(self.accept("ALL"))
        a["table"] = self.reference()
        a["varying"] = self.reference() if self.accept("VARYING") else None
        a["on"] = None
        if self.at("AT", "END"):
            self.accept("AT")
            self.expect("END")
            a["on"] = self.body()
        a["whens"] = []
        while self.at("WHEN"):
            line = self.next().line
            cond = self.condition()
            if self.at("NEXT") and self.peek().text == "SENTENCE":
                a["whens"].append((line, cond, self.body()))
            else:
                a["whens"].append((line, cond, self.statements()))
        self.accept("END-SEARCH")

    def s_set(self, a: dict[str, Any]) -> None:
        a["actions"] = []
        if self.at("ENVIRONMENT") and self.peek().kind != WORD:  # GnuCOBOL
            self.i += 2
            self.expect("TO")
            self.operand()
            return
        while True:
            if self.at("ADDRESS"):
                self.i += 1
                self.expect("OF")
                targets: list[Any] = [AddressOf(self.reference())]
            else:
                targets = list(self.references())
            if self.accept("TO"):
                if self.at("TRUE", "FALSE"):
                    a["actions"].append(("cond", targets, self.next().text == "TRUE"))
                elif self.at("ON", "OFF"):
                    a["actions"].append(("switch", targets, self.next().text == "ON"))
                elif self.at("ENTRY"):
                    raise self.unsupported("SET ... TO ENTRY is not supported")
                else:
                    a["actions"].append(("to", targets, self.expression()))
            elif self.accept("UP"):
                self.expect("BY")
                a["actions"].append(("up", targets, self.expression()))
            else:
                self.expect("DOWN")
                self.expect("BY")
                a["actions"].append(("down", targets, self.expression()))
            if not self.starts_reference():
                return

    def _sort_keys(self) -> list[tuple[bool, list[Ref]]]:
        keys = []
        while self.at("ON", "ASCENDING", "DESCENDING"):
            self.accept("ON")
            ascending = self.expect("ASCENDING", "DESCENDING") == "ASCENDING"
            self.accept("KEY")
            self.accept("IS")
            keys.append((ascending, self.references() if self.starts_reference() else []))
        return keys

    def _sequence(self, a: dict[str, Any]) -> None:
        a["sequence"] = ""
        if self.at("COLLATING", "SEQUENCE"):
            self.accept("COLLATING")
            self.expect("SEQUENCE")
            self.accept("IS")
            a["sequence"] = self.name()

    def _file_list(self) -> list[str]:
        out = []
        while self.t.kind == WORD and self.t.text in self._files():
            out.append(self.next().text)
        if not out:
            raise self.error(f"{self.t.text} is not a file")
        return out

    def s_sort(self, a: dict[str, Any]) -> None:
        a["file"] = self.reference()
        a["keys"] = self._sort_keys()
        a["duplicates"] = False
        if self.at("WITH", "DUPLICATES"):
            self.accept("WITH")
            self.expect("DUPLICATES")
            self.accept("IN")
            self.accept("ORDER")
            a["duplicates"] = True
        self._sequence(a)
        a["using"] = a["giving"] = a["input"] = a["output"] = None
        if self.accept("USING"):
            a["using"] = self._file_list()
        elif self.accept("INPUT"):
            self.expect("PROCEDURE")
            self.accept("IS")
            first = self.procedure()
            a["input"] = (first, self.procedure() if self.accept("THROUGH", "THRU") else None)
        if self.accept("GIVING"):
            a["giving"] = self._file_list()
        elif self.accept("OUTPUT"):
            self.expect("PROCEDURE")
            self.accept("IS")
            first = self.procedure()
            a["output"] = (first, self.procedure() if self.accept("THROUGH", "THRU") else None)

    s_merge = s_sort

    def s_start(self, a: dict[str, Any]) -> None:
        a["file"] = self.name()
        a["op"], a["key"] = "=", None
        if self.accept("KEY"):
            self.accept("IS")
            a["op"] = self.relational()
            a["key"] = self.reference()
        self.phrases(a, "INVALID")
        self.accept("END-START")

    def s_stop(self, a: dict[str, Any]) -> None:
        a["run"] = bool(self.accept("RUN"))
        a["literal"] = None if a["run"] else self.literal()
        a["code"] = None
        if a["run"] and self.t.kind == NUM:
            a["code"] = self.operand()

    def s_string(self, a: dict[str, Any]) -> None:
        a["sources"] = []
        pending: list[Any] = []
        while not self.at("INTO"):
            if self.at("DELIMITED"):
                self.next()
                self.accept("BY")
                by = "SIZE" if self.accept("SIZE") else self.operand()
                a["sources"] += [(x, by) for x in pending]
                pending = []
            else:
                pending.append(self.operand())
        a["sources"] += [(x, "SIZE") for x in pending]
        self.expect("INTO")
        a["into"] = self.reference()
        a["pointer"] = None
        if self.at("WITH", "POINTER"):
            self.accept("WITH")
            self.expect("POINTER")
            a["pointer"] = self.reference()
        self.phrases(a, "OVERFLOW")
        self.accept("END-STRING")

    def s_unstring(self, a: dict[str, Any]) -> None:
        a["source"] = self.operand()
        a["delimiters"] = []
        if self.accept("DELIMITED"):
            self.accept("BY")
            while True:
                every = bool(self.accept("ALL"))
                a["delimiters"].append((self.operand(), every))
                if not self.accept("OR"):
                    break
        self.expect("INTO")
        a["into"] = []
        while self.starts_reference():
            target = self.reference()
            delimiter = count = None
            if self.accept("DELIMITER"):
                self.accept("IN")
                delimiter = self.reference()
            if self.accept("COUNT"):
                self.accept("IN")
                count = self.reference()
            a["into"].append((target, delimiter, count))
        a["pointer"] = a["tallying"] = None
        if self.at("WITH", "POINTER"):
            self.accept("WITH")
            self.expect("POINTER")
            a["pointer"] = self.reference()
        if self.accept("TALLYING"):
            self.accept("IN")
            a["tallying"] = self.reference()
        self.phrases(a, "OVERFLOW")
        self.accept("END-UNSTRING")

    def s_write(self, a: dict[str, Any]) -> None:
        a["record"] = self.reference()
        a["from"] = self.operand() if self.accept("FROM") else None
        a["advancing"] = None
        if self.at("BEFORE", "AFTER"):
            when = self.next().text
            self.accept("ADVANCING")
            if self.accept("PAGE"):
                a["advancing"] = (when, "PAGE")
            else:
                if self.t.kind == WORD and self.t.text in self.program.mnemonics:
                    a["advancing"] = (when, "MNEMONIC")
                    self.next()
                else:
                    a["advancing"] = (when, self.operand())
                    self.accept("LINE", "LINES")
        self.phrases(a, "INVALID", "EOP")
        self.accept("END-WRITE")

    def s_unlock(self, a: dict[str, Any]) -> None:
        a["file"] = self.name()
        self.accept("RECORD", "RECORDS")

    def s_commit(self, a: dict[str, Any]) -> None:
        pass

    s_rollback = s_commit


def _switch_number(device: str) -> int:
    for prefix in ("SWITCH-", "SW", "UPSI-"):
        rest = device[len(prefix) :]
        if device.startswith(prefix) and rest.isdigit():
            return int(rest)
    return 0


def _float_literal(text: str) -> bool:
    head, e, tail = text.partition("E")
    return bool(e) and head.replace(".", "", 1).isdigit() and (not tail or tail.isdigit())


def read_tokens(path: Path | str, copy_dirs: list[Path] = (), fmt: str = "auto") -> list[Token]:
    """Tokens of a program, with the CICS interface added when it is used."""
    from .online import add_interface

    return add_interface(Preprocessor(list(copy_dirs), fmt).file(path))


def parse_file(path: Path | str, copy_dirs: list[Path] = (), fmt: str = "auto") -> list[Program]:
    tokens = read_tokens(path, copy_dirs, fmt)
    programs = Parser(tokens).source()
    for p in programs:
        p.tokens = tokens
    return programs
