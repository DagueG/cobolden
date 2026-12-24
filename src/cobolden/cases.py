"""Test cases: what a program receives, and what it does with it."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class FileInput:
    organization: str
    records: list[bytes] = field(default_factory=list)
    keys: tuple[tuple[int, int], ...] = ()
    duplicates: tuple[bool, ...] = ()
    low: int = 0
    high: int = 0
    present: bool = True
    numbers: list[int] = field(default_factory=list)  # RELATIVE record numbers

    def copy(self) -> FileInput:
        return FileInput(self.organization, list(self.records), self.keys, self.duplicates, self.low, self.high, self.present,
                         list(self.numbers))

    def key(self, record: bytes) -> bytes:
        offset, size = self.keys[0]
        return record[offset : offset + size]

    def tidy(self) -> None:
        """Indexed files are ordered by key, without duplicates."""
        if self.organization == "INDEXED" and self.keys:
            unique: dict[bytes, bytes] = {}
            for record in self.records:
                unique.setdefault(self.key(record), record)
            self.records = [unique[k] for k in sorted(unique)]
        elif self.organization == "RELATIVE":
            self.numbers = list(range(1, len(self.records) + 1))


@dataclass(slots=True)
class Case:
    files: dict[str, FileInput] = field(default_factory=dict)
    stdin: list[bytes] = field(default_factory=list)
    args: list[bytes] = field(default_factory=list)
    faults: dict[tuple[str, str, int], str] = field(default_factory=dict)  # (file, verb, n) -> status
    replies: dict[tuple[str, int, int], bytes] = field(default_factory=dict)  # (stub, n, argument) -> bytes
    clock: dict[str, str] = field(default_factory=dict)
    name: str = ""
    reason: str = ""  # what it was built to reach

    def copy(self) -> Case:
        return Case({k: f.copy() for k, f in self.files.items()}, list(self.stdin), list(self.args), dict(self.faults),
                    dict(self.replies), dict(self.clock))

    def digest(self) -> str:
        h = hashlib.sha256()
        for path, f in sorted(self.files.items()):
            h.update(repr((path, f.present, f.records if f.present else ())).encode())
        h.update(repr((self.stdin, self.args, sorted(self.faults.items()), sorted(self.replies.items()), sorted(self.clock.items()))).encode())
        return h.hexdigest()[:16]

    def weight(self) -> int:
        """Smaller is easier to read."""
        return (sum(len(f.records) for f in self.files.values()) * 4 + len(self.stdin) + len(self.faults) * 3 + len(self.replies))


@dataclass(slots=True)
class Result:
    """What one run did."""

    ending: str  # normal, abend, fault, loop
    detail: str
    code: int
    stdout: list[bytes]
    files: dict[str, Any]  # path -> Dataset, afterwards
    args: list[bytes]
    covered: set[int]
    branches: set[tuple[int, Any]]
    decided: set[tuple[Any, ...]] = field(default_factory=set)
    path: list[Any] = field(default_factory=list)
    events: list[Any] = field(default_factory=list)
    layer: Any = None
    findings: dict[Any, str] = field(default_factory=dict)
    calls: list[tuple[str, int, list[bytes], list[bytes]]] = field(default_factory=list)  # stubbed CALLs: before, after
    uses: set[tuple[int, str, int, int]] = field(default_factory=set)  # entries of small tables, see Machine.uses
    undefined: bool = False  # a number was read from bytes that are not one
    execs: list[Any] = field(default_factory=list)  # every EXEC, see cics.Call
    defaults: dict[tuple[str, int, int], bytes] = field(default_factory=dict)  # replies actually given
