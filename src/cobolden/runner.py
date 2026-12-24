"""Runs test cases under GnuCOBOL and compares with our machine.

GnuCOBOL has the last word: expected results are recorded from it, and a case
on which the two disagree is reported, never published as a test.
"""

from __future__ import annotations

import calendar
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ast import Program
from .cases import Case, FileInput
from .layout import IBM, Dialect

NATIVE = Path(__file__).parent / "native"
KNOWN = {"CEE3ABD", "ILBOABN0", "MVSWAIT", "ILBOWAT0"}


class BuildError(Exception):
    pass


@dataclass(slots=True)
class Outcome:
    ending: str
    code: int
    stdout: list[bytes]
    files: dict[str, Any]  # path -> list of records, or None when absent
    args: list[bytes]
    lines: set[tuple[str, int]] = field(default_factory=set)  # (program, line) executed
    stderr: str = ""
    seen: list[bytes] = field(default_factory=list)  # storage shown to each EXEC
    online: bool = False


def _run(command: list[str], cwd: Path, **options: Any) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, cwd=cwd, capture_output=True, check=False, **options)


class Runner:
    def __init__(self, sources: list[Path], programs: list[Program], work: Path, copy_dirs: list[Path] = (), dialect: Dialect = IBM,
                 shapes: dict[str, Any] | None = None, stubs: set[str] = frozenset(), fmt: str = "fixed",
                 statements: list[Any] = ()):
        self.sources, self.programs, self.work = sources, programs, work
        self.copy_dirs, self.dialect, self.shapes = list(copy_dirs), dialect, shapes or {}
        self.stubs = sorted(stubs - KNOWN)
        self.fmt = fmt
        self.bin = work / "bin"
        (self.bin / "plain").mkdir(parents=True, exist_ok=True)
        self.loaders: dict[tuple[Any, ...], tuple[str, str]] = {}
        self.statements = statements
        self.translated = any(x.verb == "EXEC" for x in statements)
        self.online = any(x.verb == "EXEC" and x.a["kind"] == "CICS" for x in statements)
        self.where: list[tuple[str, int]] = []  # line of the translated main program -> original

    # -- building ----------------------------------------------------------

    def build(self) -> None:
        std = "ibm" if self.dialect.name == "ibm" else "default"
        for source in self.sources:
            include = [x for d in self.copy_dirs for x in ("-I", str(d.resolve()))]
            translated = self.translated and source == self.sources[0]
            if translated:
                from .online import translate

                text, self.where = translate(source, self.copy_dirs, self.programs[0], self.statements, self.fmt)
                source = self.bin / (source.stem + ".cob")
                source.write_text(text, encoding="latin-1")
            for name in [self.programs[0].name] if translated else self._names(source):
                command = ["cobc", "-m", "--save-temps", f"-std={std}", "-ftraceall", "-fcallfh=cobolden_fh", *include,
                           *(["-free"] if translated or self.fmt == "free" else []), "-o", f"{name}.so", str(source.resolve())]
                done = _run(command, self.bin)
                if done.returncode:
                    raise BuildError(done.stderr.decode("latin-1")[:2000])
                if self.shapes:
                    # GnuCOBOL 3.1 can crash behind an external file handler
                    # (OPEN after an OPEN that failed), so only the tests that
                    # need a file to fail go through ours.
                    plain = [x for x in command if not x.startswith(("-fcallfh", "--save"))]
                    plain[plain.index("-o") + 1] = f"plain/{name}.so"
                    _run(plain, self.bin)
                break
        main = self.programs[0]
        self.entry = main.name
        if main.using:
            # A program with parameters is called from COBOL, so that EXIT
            # PROGRAM leaves it as it would in production.
            self.entry = "GOLDMAIN"
            names = [f"A{k}" for k in range(len(main.using))]
            (self.bin / "GOLDMAIN.cob").write_text("\n".join([
                "       IDENTIFICATION DIVISION.", "       PROGRAM-ID. GOLDMAIN.", "       DATA DIVISION.", "       LINKAGE SECTION.",
                *(f"       01 {x} PIC X." for x in names),
                f"       PROCEDURE DIVISION USING {' '.join(names)}.",
                f'           CALL "{main.name}" USING {" ".join(names)}.', "           GOBACK.", ""]))
            done = _run(["cobc", "-m", "-std=default", "GOLDMAIN.cob"], self.bin)
            if done.returncode:
                raise BuildError(done.stderr.decode("latin-1")[:2000])
        (self.bin / "stubs.h").write_text("".join(f'STUB("{name}", {name.replace("-", "__")})\n' for name in self.stubs))
        flags = _run(["cob-config", "--cflags"], self.bin).stdout.decode().split()
        libs = _run(["cob-config", "--libs"], self.bin).stdout.decode().split()
        done = _run(["gcc", "-O1", "-w", "-rdynamic", *flags, "-I", str(self.bin), str(NATIVE / "driver.c"), "-o", "driver", *libs], self.bin)
        if done.returncode:
            raise BuildError(done.stderr.decode("latin-1")[:2000])

    def universe(self, source: Path, name: str) -> set[int]:
        """Lines holding a statement, taken from the C code of cobc."""
        text = (self.bin / f"{source.stem}.c").read_text(encoding="latin-1")
        out: set[int] = set()
        if self.where and source == self.sources[0]:
            for line in self._marks(text, source.stem):
                file, original = self.where[line - 1]
                if Path(file) == source:
                    out.add(original)
            return out
        return self._marks(text, source.stem)

    @staticmethod
    def _marks(text: str, stem: str) -> set[int]:
        out = set()
        for line, verb, file in re.findall(r"/\* Line: (\d+)\s*: (.*?)\s*: (\S+) \*/", text):
            if Path(file).stem.upper() == stem.upper() and verb.split()[0] not in ("Entry", "Section", "Exit", "Paragraph"):
                out.add(int(line))
        return out

    def _names(self, source: Path) -> list[str]:
        return [p.name for p in self.programs if Path(p.file).resolve() == source.resolve()]

    def _loader(self, f: FileInput) -> tuple[str, str]:
        """COBOL programs that fill and empty an indexed or relative file."""
        key = (f.organization, f.high, f.keys, f.duplicates)
        if key in self.loaders:
            return self.loaders[key]
        n = len(self.loaders) + 1
        names = f"LOAD{n:03}", f"DUMP{n:03}"
        select, records = [], [f"       01 R.\n           05 R-DATA PIC X({f.high})."]
        if f.organization == "INDEXED":
            for k, (offset, size) in enumerate(f.keys):
                skip = f"           05 FILLER PIC X({offset}).\n" if offset else ""
                records.append(f"       01 R{k}.\n{skip}           05 KEY{k} PIC X({size}).")
                if k == 0:
                    select.append("           RECORD KEY IS KEY0")
                else:
                    select.append(f"           ALTERNATE RECORD KEY IS KEY{k}" + (" WITH DUPLICATES" if f.duplicates[k] else ""))
            organization = "INDEXED"
        else:
            organization = "RELATIVE"
        for name, dump in zip(names, (False, True)):
            text = f"""       IDENTIFICATION DIVISION.
       PROGRAM-ID. {name}.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT F ASSIGN TO WS-F ORGANIZATION IS {organization}
           ACCESS MODE IS SEQUENTIAL
{chr(10).join(select)}
           FILE STATUS IS WS-S.
           SELECT G ASSIGN TO WS-G ORGANIZATION IS SEQUENTIAL
           FILE STATUS IS WS-T.
       DATA DIVISION.
       FILE SECTION.
       FD F.
{chr(10).join(records)}
       FD G.
       01 G-R PIC X({f.high}).
       WORKING-STORAGE SECTION.
       01 WS-F PIC X(200).
       01 WS-G PIC X(200).
       01 WS-S PIC XX.
       01 WS-T PIC XX.
       PROCEDURE DIVISION.
       MAIN-P.
           ACCEPT WS-F FROM ENVIRONMENT "INDEXED_FILE".
           ACCEPT WS-G FROM ENVIRONMENT "PLAIN_FILE".
"""
            if dump:
                text += """           OPEN INPUT F.
           IF WS-S NOT = "00" MOVE 1 TO RETURN-CODE STOP RUN.
           OPEN OUTPUT G.
       NEXT-P.
           READ F NEXT RECORD AT END GO TO LAST-P.
           WRITE G-R FROM R.
           GO TO NEXT-P.
"""
            else:
                text += """           OPEN OUTPUT F.
           OPEN INPUT G.
       NEXT-P.
           READ G AT END GO TO LAST-P.
           WRITE R FROM G-R.
           IF WS-S NOT = "00" AND NOT = "02"
              DISPLAY "LOAD " WS-S MOVE 1 TO RETURN-CODE STOP RUN.
           GO TO NEXT-P.
"""
            text += "       LAST-P.\n           CLOSE F G.\n           STOP RUN.\n"
            (self.bin / f"{name}.cob").write_text(text)
            done = _run(["cobc", "-x", "-std=default", "-frelax-syntax-checks", "-o", name, f"{name}.cob"], self.bin)
            if done.returncode:
                raise BuildError(done.stderr.decode("latin-1")[:2000])
        self.loaders[key] = names
        return names

    # -- files -------------------------------------------------------------

    def _write_file(self, f: FileInput, path: Path, spare: Path) -> None:
        if f.organization == "LINE SEQUENTIAL":
            path.write_bytes(b"".join(r.rstrip(b" ") + b"\n" for r in f.records))
        elif f.organization == "SEQUENTIAL":
            if f.low != f.high:
                path.write_bytes(b"".join(len(r).to_bytes(2, "big") + b"\0\0" + r for r in f.records))
            else:
                path.write_bytes(b"".join(r.ljust(f.high) for r in f.records))
        else:
            load, _ = self._loader(f)
            spare.write_bytes(b"".join(r.ljust(f.high) for r in f.records))
            done = _run([str(self.bin / load)], path.parent, env={**os.environ, "INDEXED_FILE": path.name, "PLAIN_FILE": str(spare)})
            spare.unlink()
            if done.returncode:
                raise BuildError(f"loading {path.name}: {done.stdout.decode('latin-1')}{done.stderr.decode('latin-1')}")

    def _read_file(self, f: FileInput, path: Path, spare: Path) -> list[bytes] | None:
        if not path.exists():
            return None
        if f.organization in ("INDEXED", "RELATIVE"):
            _, dump = self._loader(f)
            done = _run([str(self.bin / dump)], path.parent, env={**os.environ, "INDEXED_FILE": path.name, "PLAIN_FILE": str(spare)})
            if done.returncode:
                return None
            data = spare.read_bytes()
            spare.unlink()
        else:
            data = path.read_bytes()
        if f.organization == "LINE SEQUENTIAL":
            return data.split(b"\n")[:-1]
        if f.organization == "SEQUENTIAL" and f.low != f.high:
            out, k = [], 0
            while k + 4 <= len(data):
                size = int.from_bytes(data[k : k + 2], "big")
                out.append(data[k + 4 : k + 4 + size])
                k += 4 + size
            return out
        size = f.high or 1
        return [data[k : k + size] for k in range(0, len(data), size)]

    # -- running -----------------------------------------------------------

    def run(self, case: Case, timeout: float = 20, keep: Path | None = None, execs: list[Any] = ()) -> Outcome:
        folder = keep or self.work / "run"
        shutil.rmtree(folder, ignore_errors=True)
        data, control = folder / "data", folder / "case"
        data.mkdir(parents=True)
        control.mkdir()
        for path, f in case.files.items():
            if f.present and not self.online:
                self._write_file(f, data / path, control / "spare")
        for n, call in enumerate(execs, 1):
            blob = b"%05d" % call.number + call.code.to_bytes(4, "little") + len(call.before).to_bytes(4, "little")
            for shown, answer in zip(call.before, call.after):
                blob += len(shown).to_bytes(4, "little") + (-1 if answer is None else len(answer)).to_bytes(4, "little", signed=True)
                blob += answer or b""
            (control / f"exec.{n}").write_bytes(blob)
        for k, value in enumerate(case.args):
            (control / f"arg.{k}").write_bytes(value)
        for (name, n, k), value in case.replies.items():
            (control / f"reply.{name}.{n}.{k}").write_bytes(value)
        (control / "faults").write_text("".join(f"{p} {verb} {n} {status}\n" for (p, verb, n), status in sorted(case.faults.items())))
        date, time_ = case.clock.get("DATE YYYYMMDD", "20261224"), case.clock.get("TIME", "10301500")
        env = {**os.environ, "COB_LIBRARY_PATH": f"{self.bin}/plain:{self.bin}" if not case.faults else str(self.bin), "COB_SET_TRACE": "Y", "COB_TRACE_FILE": str(control / "trace"),
               "TZ": "UTC", "COBOLDEN_TIME": str(calendar.timegm(time.strptime(date + time_[:6], "%Y%m%d%H%M%S")))}
        try:
            done = _run([str(self.bin / "driver"), self.entry, str(control.resolve())], data, env=env, timeout=timeout,
                        input=b"".join(line + b"\n" for line in case.stdin))
            code, stdout, stderr = done.returncode, done.stdout, done.stderr.decode("latin-1")
        except subprocess.TimeoutExpired as x:
            code, stdout, stderr = -1, x.stdout or b"", "timeout"
        ending = "normal"
        if stderr == "timeout":
            ending = "loop"
        elif (control / "ending").exists():
            ending = "abend"
            mark = (control / "ending").read_text().split()
            ending, code = (mark[0], int(mark[1])) if len(mark) > 1 else (mark[0], 0)
        elif code < 0 or "libcob: error" in stderr or re.search(r"attempt to reference|caught signal|abnormal", stderr):
            ending = "fault"
        lines = stdout.split(b"\n")
        if lines and not lines[-1]:
            lines.pop()
        files = {}
        for path in {*case.files, *self.shapes} if not self.online else ():
            f = case.files.get(path) or self._empty(path)
            files[path] = self._read_file(f, data / path, control / "spare")
        args = [(control / f"argout.{k}").read_bytes() if (control / f"argout.{k}").exists() else b"" for k in range(len(case.args))]
        seen = []
        while (control / f"seen.{len(seen) + 1}").exists():
            seen.append((control / f"seen.{len(seen) + 1}").read_bytes())
        trace = self._trace(control / "trace")
        if self.where:
            name = self.programs[0].name
            trace = {(p, line) for p, line in trace if p != name} | {
                (p, self.where[line - 1][1]) for p, line in trace if p == name and Path(self.where[line - 1][0]) == self.sources[0]}
        return Outcome(ending, code, lines, files, args, trace, stderr, seen, self.online)

    def _empty(self, path: str) -> FileInput:
        s = self.shapes[path]
        return FileInput(s.entry.organization, [], s.keys, s.duplicates, s.low, s.high)

    @staticmethod
    def _trace(path: Path) -> set[tuple[str, int]]:
        out = set()
        if path.exists():
            for line in path.read_text(encoding="latin-1").splitlines():
                m = re.match(r"Program-Id:\s+(\S+)\s+(?!Entry:|Paragraph:|Section:|Exit:)\S.*Line:\s+(\d+)", line)
                if m:
                    out.add((m.group(1), int(m.group(2))))
        return out


def compare(result: Any, outcome: Outcome, inputs: dict[str, FileInput]) -> list[str]:
    """Differences between our machine and GnuCOBOL, in plain words."""
    out = []
    if result.execs or outcome.seen:
        ours_seen = [b"".join(c.before) for c in result.execs]
        for k in range(max(len(ours_seen), len(outcome.seen))):
            a = ours_seen[k] if k < len(ours_seen) else None
            b = outcome.seen[k] if k < len(outcome.seen) else None
            if a != b:
                command = result.execs[k].command if k < len(result.execs) else "none"
                at = next((i for i in range(min(len(a or b""), len(b or b""))) if a[i] != b[i]), 0) if a and b else 0  # type: ignore[index]
                out.append(f"EXEC {k + 1} ({command}) byte {at + 1}: ours {(a or b'')[max(0, at - 6):at + 24]!r}, "
                           f"GnuCOBOL {(b or b'')[max(0, at - 6):at + 24]!r}")
                break
        if outcome.online and result.ending == outcome.ending == "normal":
            return out
    if result.ending != outcome.ending:
        out.append(f"ending: ours {result.ending} {result.detail}, GnuCOBOL {outcome.ending} {outcome.code} {outcome.stderr.strip()[-200:]}")
    elif result.ending != "fault" and result.code != outcome.code and result.ending != "loop":
        out.append(f"return code: ours {result.code}, GnuCOBOL {outcome.code}")
    if result.stdout != outcome.stdout:
        for k in range(max(len(result.stdout), len(outcome.stdout))):
            a = result.stdout[k] if k < len(result.stdout) else None
            b = outcome.stdout[k] if k < len(outcome.stdout) else None
            if a != b:
                out.append(f"output line {k + 1}: ours {a!r}, GnuCOBOL {b!r}")
                break
    for path, theirs in outcome.files.items():
        data = result.files.get(path)
        ours = None if data is None else [r[1] if isinstance(r, tuple) else bytes(r) for r in data.records]
        if ours != theirs and not (ours is None and theirs is None):
            if ours is None or theirs is None:
                out.append(f"file {path}: ours {'absent' if ours is None else len(ours)}, GnuCOBOL {'absent' if theirs is None else len(theirs)}")
                continue
            for k in range(max(len(ours), len(theirs))):
                a = ours[k] if k < len(ours) else None
                b = theirs[k] if k < len(theirs) else None
                if a != b:
                    at = next((i for i in range(min(len(a or b""), len(b or b""))) if a[i] != b[i]), -1) if a and b else -1  # type: ignore[index]
                    out.append(f"file {path} record {k + 1} byte {at + 1}: ours {(a or b'')[max(0, at - 4):at + 24]!r}, "
                               f"GnuCOBOL {(b or b'')[max(0, at - 4):at + 24]!r}")
                    break
    for k, (a, b) in enumerate(zip(result.args, outcome.args)):
        if a != b:
            out.append(f"argument {k + 1}: ours {a!r}, GnuCOBOL {b!r}")
    return out
