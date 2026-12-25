"""Checks a translation of a COBOL program, whatever its language.

The translation is run in a folder that holds the input files under their
COBOL names, as plain records one after the other: indexed and relative files
are given in key order. Standard input, exit code and printed lines are the
same as the original's. Whatever files it leaves are compared field by field.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .files import lines as printed_lines
from .runner import Outcome
from .suite import Failure, case_from_json, error_line, line_differences, outcome_from_json, record_differences, show

if TYPE_CHECKING:
    from .cobj import Translated

NOW = "2026-12-24T10:30:15"


def flat(records: list[bytes], low: int, high: int, organization: str) -> bytes:
    if organization == "LINE SEQUENTIAL":
        return b"".join(r.rstrip(b" ") + b"\n" for r in records)
    if low != high and organization == "SEQUENTIAL":
        return b"".join(len(r).to_bytes(2, "big") + b"\0\0" + r for r in records)
    return b"".join(r.ljust(high) for r in records)


def unflat(data: bytes, low: int, high: int, organization: str) -> list[bytes]:
    if organization == "REPORT":
        return printed_lines(data)
    if organization == "LINE SEQUENTIAL":
        return data.split(b"\n")[:-1]
    if low != high and organization == "SEQUENTIAL":
        out, k = [], 0
        while k + 4 <= len(data):
            size = int.from_bytes(data[k : k + 2], "big")
            out.append(data[k + 4 : k + 4 + size])
            k += 4 + size
        return out
    return [data[k : k + high] for k in range(0, len(data), high or 1)]


def runnable(row: dict[str, Any]) -> bool:
    """A translation cannot be made to suffer a disk failure, and online
    programs have no command line."""
    return not (row.get("faults") or row.get("replies") or row.get("execs")) and row["expected"]["ending"] in ("normal", "abend")


def _from_here(word: str) -> str:
    """Each test runs in a folder of its own: paths are made absolute, those
    of a class path too."""
    parts = word.split(os.pathsep)
    return os.pathsep.join(str(Path(x).resolve()) for x in parts) if word and all(x and Path(x).exists() for x in parts) else word


def verify(suite: dict[str, Any], command: list[str], work: Path, timeout: float = 20, java: Translated | None = None) -> tuple[list[Failure], int, int]:
    """(failures, skipped, ran)"""
    failures: list[Failure] = []
    skipped = ran = 0
    command = java.command if java else [_from_here(x) for x in command]
    for row in suite["cases"]:
        if not runnable(row):
            skipped += 1
            continue
        ran += 1
        case, expected = case_from_json(row), outcome_from_json(row["expected"])
        folder = work / "translation"
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        for name, f in case.files.items():
            if f.present:
                (folder / name).write_bytes(flat(f.records, f.low, f.high, f.organization))
        env = {**(java.environment(case) if java else os.environ), "COBOLDEN_NOW": NOW}
        if java:
            java.prepare(case, folder)
        for k, value in enumerate(case.args, 1):
            env[f"COBOLDEN_ARG{k}"] = value.hex()
        try:
            done = subprocess.run(command, cwd=folder, env=env, capture_output=True, check=False, timeout=timeout,
                                  input=b"".join(x + b"\n" for x in case.stdin))
            if java:
                java.collect(case, folder, [x for x, records in expected.files.items() if records is not None])
            problems = _compare(expected, done, folder, suite, case, java is not None)
        except subprocess.TimeoutExpired:
            problems = [f"still running after {timeout:g} seconds"]
        if problems:
            failures.append(Failure(case.name, case.reason, problems))
    return failures, skipped, ran


_NUMBER = re.compile(rb"[+-]?\d[\d.]*[+-]?")


def reading(line: bytes) -> bytes:
    """A printed line, whatever the form of its numbers: DISPLAY shows a
    signed or packed one as 01234-, -012.34 or -0000001234, depending on the
    compiler and its settings."""

    def plain(m: re.Match[bytes]) -> bytes:
        text = m[0].replace(b".", b"")
        return (b"-" if b"-" in text else b"") + text.strip(b"+-").lstrip(b"0")

    return _NUMBER.sub(plain, line)


def _compare(expected: Outcome, done: subprocess.CompletedProcess[bytes], folder: Path, suite: dict[str, Any], case: Any,
             numbers: bool = False) -> list[str]:
    out = []
    if expected.ending == "abend":
        if done.returncode == 0:
            out.append(f"ends normally, the original abends with code {expected.code}")
    elif done.returncode != expected.code % 256:
        error = error_line(done.stderr.decode("utf-8", "replace"))
        out.append(f"exit code {done.returncode}, expected {expected.code % 256}" + (f" ({error})" if error else ""))
    lines = [x.rstrip() for x in done.stdout.split(b"\n")]
    while lines and not lines[-1]:
        lines.pop()
    wanted = [x.rstrip() for x in expected.stdout]
    while wanted and not wanted[-1]:
        wanted.pop()
    if numbers and [reading(x) for x in lines] == [reading(x) for x in wanted]:
        lines = wanted
    if lines != wanted:
        n = next((k for k, (a, b) in enumerate(zip(wanted, lines)) if a != b and not (numbers and reading(a) == reading(b))), min(len(lines), len(wanted)))
        out.append(f"output line {n + 1}: expected {show(wanted[n]) if n < len(wanted) else 'nothing'}, "
                   f"got {show(lines[n]) if n < len(lines) else 'nothing'}")
    for name, records in expected.files.items():
        f = case.files.get(name)
        info = suite.get("files", {}).get(name)
        organization, low, high = (f.organization, f.low, f.high) if f else (info or ["SEQUENTIAL", 0, len(records[0]) if records else 1])
        path = folder / name
        got = unflat(path.read_bytes(), low, high, organization) if path.exists() else None
        if records is None and got is None or (records == [] and got is None):
            continue
        out += line_differences(name, records, got) if organization == "REPORT" else record_differences(name, suite["layouts"].get(name, []), records, got)
    return out
