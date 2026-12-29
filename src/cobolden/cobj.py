"""Java made from COBOL by Hagane COBOL or opensource COBOL 4J, run on the tests of the original.

``cobj`` translates the program and what it calls. Its indexed files have a
format of their own, so they are filled and read back by small COBOL programs
that it translates too. Everything else goes the way of any translation, see
``migration.py``.
"""

from __future__ import annotations

import calendar
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .cases import Case, FileInput
from .runner import KNOWN, NATIVE, BuildError, alias, loader, tame
from .suite import Project, called

KEYED = ("INDEXED", "RELATIVE")
ABENDS = {"CEE3ABD", "ILBOABN0"}


class Rejected(BuildError):
    pass


def translator() -> str:
    """Whose ``cobj`` is on the PATH: both have the same name."""
    shown = subprocess.run(["cobj", "--version"], capture_output=True, check=False).stdout
    return "Hagane COBOL" if b"Hagane COBOL" in shown else "opensource COBOL 4J"


def _stub(name: str) -> str:
    end = "           MOVE 16 TO RETURN-CODE.\n           STOP RUN.\n" if name in ABENDS else "           GOBACK.\n"
    return (f"       IDENTIFICATION DIVISION.\n       PROGRAM-ID. {alias(name)}.\n       DATA DIVISION.\n       WORKING-STORAGE SECTION.\n"
            f"       01 UNUSED PIC X.\n       PROCEDURE DIVISION.\n{end}")


def _caller(program: str, sizes: list[int]) -> str:
    """A main program that passes the parameters, and keeps what they became."""
    n = range(1, len(sizes) + 1)
    rows = ["       IDENTIFICATION DIVISION.", "       PROGRAM-ID. GOLDMAIN.", "       ENVIRONMENT DIVISION.", "       INPUT-OUTPUT SECTION.",
            "       FILE-CONTROL.", *(f'           SELECT F{k} ASSIGN TO "cobolden.arg{k}" ORGANIZATION SEQUENTIAL.' for k in n),
            "       DATA DIVISION.", "       FILE SECTION."]
    for k, size in zip(n, sizes):
        rows += [f"       FD F{k}.", f"       01 R{k} PIC X({size})."]
    rows += ["       WORKING-STORAGE SECTION.", *(f"       01 A{k} PIC X({size})." for k, size in zip(n, sizes)), "       PROCEDURE DIVISION."]
    for k in n:
        rows += [f"           OPEN INPUT F{k}. READ F{k} INTO A{k}. CLOSE F{k}."]
    rows += [f'           CALL "{program}" USING', *(f"               A{k}" for k in n), "           ."]
    for k in n:
        rows += [f"           OPEN OUTPUT F{k}. WRITE R{k} FROM A{k}. CLOSE F{k}."]
    return "\n".join([*rows, "           STOP RUN.", ""])


class Translated:
    def __init__(self, project: Project, suite: dict[str, Any], work: Path):
        if (command := shutil.which("cobj")) is None:
            raise ValueError("cobj not found; install Hagane COBOL and put it on the PATH")
        self.cobj, self.project, self.suite = command, project, suite
        self.bin, self.work = work / "java", work
        self.bin.mkdir(parents=True, exist_ok=True)
        lib = Path(command).resolve().parent.parent / "lib"
        jars = [lib / x / "libcobj.jar" for x in ("hagane-cobol", "opensourcecobol4j")]
        classes = [str(self.bin.resolve()), *os.environ.get("CLASSPATH", "").split(os.pathsep), *(str(x) for x in jars if x.exists())]
        self.env = {**os.environ, "CLASSPATH": os.pathsep.join(x for x in classes if x), "TZ": "UTC",
                    "COB_VARSEQ_FORMAT": "0"}  # variable-length records as GnuCOBOL writes them; only Hagane COBOL knows it
        self.std = "ibm" if project.dialect == "ibm" else "default"
        self.loaders: dict[tuple[Any, ...], tuple[str, str]] = {}
        self.filled: dict[tuple[Any, ...], Path] = {}
        self.shapes = project.explorer(seconds=1).shapes
        self._build()

    # -- building ----------------------------------------------------------

    def _compile(self, name: str, text: str, *options: str) -> None:
        source = self.bin / f"{name}.cbl"
        source.write_text(text, encoding="latin-1")
        done = subprocess.run([self.cobj, *options, source.name], cwd=self.bin, env=self.env, capture_output=True, check=False)
        errors = [x for x in (done.stdout + done.stderr).decode("utf-8", "replace").splitlines() if re.search(r"\berror\b", x, re.IGNORECASE)]
        if done.returncode or errors:
            raise Rejected("\n".join(errors[:5]) or f"cobj ends with code {done.returncode}")

    def _build(self) -> None:
        p = self.project
        free = p.fmt == "free"
        folders = [x for d in [*p.copy_dirs, p.source.resolve().parent] for x in ("-I", str(Path(d).resolve()))]
        for source in p.sources:
            self._compile(source.stem, tame(source.read_text(encoding="latin-1"), not free), f"-std={self.std}", *(["-free"] if free else []), *folders)
        missing = {*self.suite.get("stubs", []), *p.unknown, *(called(p.programs) & KNOWN)}
        for name in sorted(missing):
            self._compile(alias(name), _stub(name))
        self.main = p.programs[0].name
        sizes = next(([len(x) // 2 - 2 if x.startswith("hex:") else len(x) for x in row["args"]] for row in self.suite["cases"] if row.get("args")), [])
        if sizes:
            self._compile("GOLDMAIN", _caller(self.main, sizes))
            self.main = "GOLDMAIN"
        clock = self.work / "clock.so"
        done = subprocess.run(["gcc", "-O1", "-w", "-shared", "-fPIC", str(NATIVE / "clock.c"), "-o", str(clock), "-ldl"], capture_output=True, check=False)
        if done.returncode == 0:
            self.env["LD_PRELOAD"] = str(clock.resolve())

    def _loader(self, f: FileInput) -> tuple[str, str]:
        key = (f.organization, f.high, f.keys, f.duplicates)
        if key not in self.loaders:
            n = len(self.loaders) + 1
            names = f"LOAD{n:03}", f"DUMP{n:03}"
            for name, text in zip(names, loader(f, names)):
                self._compile(name, text)
            self.loaders[key] = names
        return self.loaders[key]

    def _keyed(self, program: str, folder: Path, name: str, plain: Path) -> bool:
        done = subprocess.run(["java", program], cwd=folder, capture_output=True, check=False,
                              env={**self.env, "INDEXED_FILE": name, "PLAIN_FILE": str(plain.resolve())})
        return done.returncode == 0

    # -- one test ----------------------------------------------------------

    command = property(lambda self: ["java", self.main])

    def environment(self, case: Case) -> dict[str, str]:
        date, hour = case.clock.get("DATE YYYYMMDD", "20261224"), case.clock.get("TIME", "10301500")
        seconds = calendar.timegm(time.strptime(date + hour[:6], "%Y%m%d%H%M%S"))
        return {**self.env, "COBOLDEN_CLOCK": f"{seconds}.{hour[6:8] or '00'}"}

    def prepare(self, case: Case, folder: Path) -> None:
        """Plain files are there already: give the keyed ones their format."""
        for name, f in case.files.items():
            if f.organization in KEYED and f.present:
                key = (f.organization, f.high, f.keys, f.duplicates, tuple(f.records))
                if key not in self.filled:
                    load, _ = self._loader(f)
                    made = self.work / "filled" / str(len(self.filled))
                    made.mkdir(parents=True)
                    if not self._keyed(load, made, "FILE", folder / name):
                        raise Rejected(f"the records of {name} cannot be loaded")
                    self.filled[key] = made / "FILE"
                shutil.copyfile(self.filled[key], folder / name)
        for k, value in enumerate(case.args, 1):
            (folder / f"cobolden.arg{k}").write_bytes(value)

    def collect(self, case: Case, folder: Path, names: list[str]) -> None:
        """Keyed files become plain again."""
        for name in names:
            f, path = case.files.get(name), folder / name
            organization, low, high = (f.organization, f.low, f.high) if f else self.suite.get("files", {}).get(name, ["", 0, 0])
            if organization not in KEYED or not path.exists():
                continue
            if f is None:
                shape = self.shapes[name]
                f = FileInput(organization, [], tuple(shape.keys), tuple(shape.duplicates), low, high, True)
            _, dump = self._loader(f)
            plain = self.work / "plain"
            plain.unlink(missing_ok=True)
            read = self._keyed(dump, folder, name, plain)
            path.unlink()
            if read:
                shutil.move(plain, path)
