"""The version of a program that a Git repository holds."""

from __future__ import annotations

import io
import re
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path

from .suite import SUFFIXES, Project

COPYBOOKS = (".cpy", ".CPY", ".dcl", ".DCL", ".copy", ".inc", ".bms", ".BMS")


def git(root: Path, *args: str) -> bytes:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    if done.returncode:
        raise ValueError(f"git {args[0]}: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout


def top(path: Path) -> Path:
    folder = path if path.is_dir() else path.resolve().parent
    return Path(git(folder, "rev-parse", "--show-toplevel").decode().strip())


def as_of(project: Project, ref: str, folder: Path, before: Path | None = None) -> Project:
    """The same project as it was at ``ref``, unpacked in ``folder``. The
    program was at ``before`` then, if it moved."""
    source = (before or project.source).resolve()
    root = top(project.source)
    inside = [p for p in (source.parent, project.source.resolve().parent, *(x.resolve() for x in (*project.copy_dirs, *project.library))) if p == root or root in p.parents]
    there = set(git(root, "ls-tree", "-r", "-d", "--name-only", ref).decode().splitlines()) | {"."}
    wanted = sorted({p.relative_to(root).as_posix() for p in inside} & there)
    folder.mkdir(parents=True, exist_ok=True)
    missing = [x for x in wanted if not (folder / ".done" / x.replace("/", "%")).exists()]
    if missing:
        with tarfile.open(fileobj=io.BytesIO(git(root, "archive", ref, "--", *missing))) as archive:
            archive.extractall(folder, filter="data")
        for x in missing:
            (folder / ".done").mkdir(exist_ok=True)
            (folder / ".done" / x.replace("/", "%")).touch()

    def moved(p: Path) -> Path:
        p = p.resolve()
        return folder / p.relative_to(root) if p == root or root in p.parents else p

    if not moved(source).is_file():
        raise ValueError(f"{source.name} is not in {ref}")
    return Project(moved(source), [moved(x) for x in project.copy_dirs], [moved(x) for x in project.library], project.dialect, project.fmt)


@dataclass(slots=True)
class Since:
    """What a branch did to the programs since it left another one."""

    start: str  # the commit they are compared with
    programs: list[Path]  # changed, by themselves or through a copybook
    moved: dict[Path, Path]  # new path -> old one
    added: list[Path]
    deleted: list[Path]


def since(folder: Path, ref: str) -> Since:
    """Compared with the commit where the branch left ``ref``: what others did
    there since is not part of the change."""
    root = top(folder)
    try:
        start = git(root, "merge-base", ref, "HEAD").decode().strip()
    except ValueError:  # no common past, or a clone that is not deep enough
        start = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    out = Since(start, [], {}, [], [])
    changed: set[Path] = set()
    names: set[str] = set()
    fields = git(root, "diff", "--name-status", "-M", "-z", start).decode().split("\0")
    while len(fields) > 1:
        kind, old = fields.pop(0), root / fields.pop(0)
        path = root / fields.pop(0) if kind[0] in "RC" else old
        if path.suffix in COPYBOOKS:
            names |= {path.stem.upper()} if kind[0] in "MR" else set()
        elif path.suffix in SUFFIXES:
            if kind[0] == "D":
                out.deleted.append(path)
            elif kind[0] in "AC":
                out.added.append(path)
            else:
                changed.add(path)
                if kind[0] == "R":
                    out.moved[path] = old
    new = git(root, "ls-files", "--others", "--exclude-standard", "-z").decode().split("\0")
    out.added += [root / x for x in new if x and Path(x).suffix in SUFFIXES]
    while names:
        users = re.compile(rf"\bCOPY\s+['\"]?({'|'.join(map(re.escape, sorted(names)))})\b|\bINCLUDE\s+({'|'.join(map(re.escape, sorted(names)))})\b", re.IGNORECASE)
        found = {root / x for x in git(root, "ls-files").decode().splitlines() if Path(x).suffix in (*SUFFIXES, *COPYBOOKS)}
        hits = {f for f in found if f.is_file() and users.search(f.read_text(encoding="latin-1"))}
        changed |= {f for f in hits if f.suffix in SUFFIXES and f not in out.added}
        names = {f.stem.upper() for f in hits if f.suffix in COPYBOOKS} - names
    out.programs = sorted(changed)
    return out
