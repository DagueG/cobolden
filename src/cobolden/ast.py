"""Syntax tree. Plain records, no behaviour."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

# -- expressions -----------------------------------------------------------


@dataclass(slots=True)
class Num:
    value: Decimal
    digits: int  # digits written, which matters when it is moved as text
    scale: int
    text: str = ""


@dataclass(slots=True)
class Str:
    value: str
    all: bool = False


@dataclass(slots=True)
class Fig:
    """Figurative constant: ZERO, SPACE, HIGH-VALUE, LOW-VALUE, QUOTE, NULL."""

    name: str
    all: bool = False


@dataclass(slots=True)
class Ref:
    name: str
    quals: tuple[str, ...] = ()
    subs: tuple[Any, ...] = ()  # expressions, or the string "ALL"
    refmod: tuple[Any, Any] | None = None
    line: int = 0
    file: str = ""
    item: Any = None  # filled in by the binder


@dataclass(slots=True)
class Func:
    name: str
    args: tuple[Any, ...] = ()
    refmod: tuple[Any, Any] | None = None
    line: int = 0


@dataclass(slots=True)
class Bin:
    op: str
    left: Any
    right: Any


@dataclass(slots=True)
class Neg:
    value: Any


@dataclass(slots=True)
class LengthOf:
    value: Any


@dataclass(slots=True)
class AddressOf:
    value: Any


# -- conditions ------------------------------------------------------------


@dataclass(slots=True)
class Rel:
    op: str  # = <> < > <= >=
    left: Any
    right: Any


@dataclass(slots=True)
class IsClass:
    value: Any
    name: str
    negated: bool = False


@dataclass(slots=True)
class IsSign:
    value: Any
    name: str  # POSITIVE NEGATIVE ZERO
    negated: bool = False


@dataclass(slots=True)
class CondName:
    ref: Ref


@dataclass(slots=True)
class Not:
    value: Any


@dataclass(slots=True)
class And:
    left: Any
    right: Any


@dataclass(slots=True)
class Or:
    left: Any
    right: Any


@dataclass(slots=True)
class Truth:
    value: bool


# -- data division ---------------------------------------------------------


@dataclass(slots=True)
class DataEntry:
    level: int
    name: str  # "" for FILLER
    line: int
    file: str
    section: str
    pic: str = ""
    usage: str = ""
    redefines: str = ""
    occurs: int = 0
    occurs_min: int = 0
    depending: Ref | None = None
    keys: list[tuple[bool, Ref]] = field(default_factory=list)  # (ascending, key)
    indexes: list[str] = field(default_factory=list)
    value: Any = None
    values: list[tuple[Any, Any]] = field(default_factory=list)  # level 88
    false_value: Any = None
    renames: tuple[Ref, Ref | None] | None = None
    sign_leading: bool | None = None
    sign_separate: bool = False
    justified: bool = False
    synchronized: bool = False
    blank_zero: bool = False
    external: bool = False
    is_global: bool = False
    fd: str = ""  # file this record belongs to
    children: list[DataEntry] = field(default_factory=list)
    parent: DataEntry | None = field(default=None, repr=False)


@dataclass(slots=True)
class FileEntry:
    name: str
    line: int
    assign: Any = None
    optional: bool = False
    organization: str = "SEQUENTIAL"
    access: str = "SEQUENTIAL"
    record_key: Ref | None = None
    alternate_keys: list[tuple[Ref, bool]] = field(default_factory=list)
    relative_key: Ref | None = None
    status: Ref | None = None
    records: list[DataEntry] = field(default_factory=list)
    is_sort: bool = False
    varying: tuple[int, int, Ref | None] | None = None
    record_size: tuple[int, int] | None = None
    linage: tuple[Any, Any, Any, Any] | None = None
    external: bool = False
    is_global: bool = False
    same_area: int = 0
    code_set: str = ""
    printed: bool = False  # a report: WRITE ... ADVANCING


# -- procedure division ----------------------------------------------------


@dataclass(slots=True)
class ProcRef:
    name: str
    section: str = ""
    line: int = 0


@dataclass(slots=True)
class Stmt:
    verb: str
    line: int
    file: str
    a: dict[str, Any] = field(default_factory=dict)
    id: int = -1
    span: tuple[int, int] = (0, 0)  # its tokens, first and last + 1

    def __getattr__(self, name: str) -> Any:  # only called when not a slot
        try:
            return self.a[name]
        except KeyError:
            raise AttributeError(f"{self.verb} has no {name}") from None


@dataclass(slots=True)
class Sentence:
    body: list[Stmt]


@dataclass(slots=True)
class Paragraph:
    name: str
    line: int
    file: str
    section: str
    sentences: list[Sentence] = field(default_factory=list)
    index: int = -1


@dataclass(slots=True)
class Section:
    name: str
    line: int
    first: int = 0  # index of its first paragraph
    last: int = -1  # index of its last paragraph
    declarative: bool = False
    use: dict[str, Any] | None = None
    segment: int = 0


@dataclass(slots=True)
class Program:
    name: str
    line: int
    file: str
    common: bool = False
    initial: bool = False
    parent: Program | None = field(default=None, repr=False)
    nested: list[Program] = field(default_factory=list)
    mnemonics: dict[str, str] = field(default_factory=dict)  # name -> device
    switches: dict[str, tuple[int, bool]] = field(default_factory=dict)  # condition -> (n, on)
    switch_names: dict[str, int] = field(default_factory=dict)
    classes: dict[str, list[tuple[Any, Any]]] = field(default_factory=dict)
    alphabets: dict[str, Any] = field(default_factory=dict)
    symbolic: dict[str, int] = field(default_factory=dict)
    collating: str = ""
    currency: str = "$"
    decimal_comma: bool = False
    files: dict[str, FileEntry] = field(default_factory=dict)
    data: list[DataEntry] = field(default_factory=list)  # level 01/77 of every section
    using: list[tuple[str, str]] = field(default_factory=list)  # (REFERENCE|VALUE, name)
    returning: str = ""
    sections: list[Section] = field(default_factory=list)
    paragraphs: list[Paragraph] = field(default_factory=list)
    tokens: list[Any] = field(default_factory=list, repr=False)  # of the whole source, copybooks included
    sql: list[tuple[int, list[Any]]] = field(default_factory=list)  # EXEC SQL in the data division
    layouts: dict[str, Any] = field(default_factory=dict, repr=False)  # dialect -> Layout, references point into it
