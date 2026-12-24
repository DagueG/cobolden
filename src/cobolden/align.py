"""What changed between two versions of a program.

Lines are compared by their tokens, so comments, case, indentation and
sequence numbers never count. Each change can be applied to the old version
alone, which tells what that change does by itself.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, fields, is_dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .ast import CondName, DataEntry, ProcRef, Program, Ref, Stmt
from .bms import copybook
from .machine import all_statements, sub_blocks
from .source import WORD, Token, lex, strip_format
from .suite import Project

PROGRAMS = (".cbl", ".cob", ".cobol")
Line = tuple[str, int]  # name of the source, line


@dataclass(slots=True)
class Change:
    """Lines of the old version, and what they became."""

    name: str  # of the source or copybook
    old: tuple[int, int]  # first line and last; the last comes before the first when there is none
    new: tuple[int, int]
    old_text: list[str]
    new_text: list[str]
    old_lines: set[int]  # those that really differ
    new_lines: set[int]
    old_words: set[str]
    new_words: set[str]
    open: tuple[int, ...] = ()  # blocks it opens and does not close: IF, EVALUATE, inline PERFORM
    needs: set[int] = field(default_factory=set)  # changes it cannot do without

    @property
    def line(self) -> int:
        return min(self.new_lines, default=self.new[0]) if self.new_text else self.old[0]


@dataclass(slots=True)
class Version:
    project: Project
    files: dict[str, Path]  # name -> path
    names: dict[str, tuple[str, int]]  # what is defined -> where
    source: Path  # of the program
    main: str  # and the name it goes by, which is the same for both versions

    @classmethod
    def of(cls, project: Project, main: str = "") -> Version:
        source = Path(project.source).resolve()
        main = main or source.stem.upper()
        self = cls(project, {}, {}, source, main)
        stem = self.stem
        files: dict[str, Path] = {}
        names: dict[str, Line] = {}
        for p in every_program(project.programs):
            for file in {t.file for t in p.tokens}:
                files.setdefault(stem(file), Path(file))
            for e in entries(p):
                for name in (e.name, *e.indexes):
                    names.setdefault(name, (stem(e.file), e.line))
            for q in p.paragraphs:
                names.setdefault(q.name, (stem(q.file), q.line))
                names.setdefault(q.section, (stem(q.file), q.line))
            names.pop("", None)
        self.files, self.names = {k: v for k, v in files.items() if v.is_file()}, names
        return self

    def stem(self, file: str | Path) -> str:
        """The name by which a source goes in both versions. A program and
        its copybook often share theirs, so copybooks keep the extension."""
        path = Path(file)
        if path == self.source or path.resolve() == self.source:
            return self.main
        return path.stem.upper() if path.suffix.lower() in PROGRAMS else path.name.upper()


def every_program(programs: list[Program]) -> Iterator[Program]:
    for p in programs:
        yield p
        yield from every_program(p.nested)


def entries(p: Program) -> Iterator[DataEntry]:
    def walk(e: DataEntry) -> Iterator[DataEntry]:
        yield e
        for child in e.children:
            yield from walk(child)

    for e in p.data:
        yield from walk(e)
    for f in p.files.values():
        for e in f.records:
            yield from walk(e)


# --------------------------------------------------------------------------
# Comparing sources
# --------------------------------------------------------------------------


def content(path: Path) -> str:
    """A source, or the copybook that a screen map stands for."""
    raw = path.read_text(encoding="latin-1")
    return copybook(raw) if path.suffix.lower() == ".bms" else raw


def _by_line(path: Path, fmt: str) -> tuple[list[str], dict[int, list[Token]]]:
    raw = content(path)
    out: dict[int, list[Token]] = {}
    for t in lex(strip_format(raw, str(path), "fixed" if path.suffix.lower() == ".bms" else fmt)):
        out.setdefault(t.line, []).append(t)
    return raw.split("\n"), out


def _slide(keys: list[Any], text: list[str], lines: list[int], first: int, last: int) -> int:
    """New lines that repeat their surroundings can be placed in several ways.
    The one that starts furthest left reads best: a whole WHEN, not its end."""
    best, up = (_margin(text[lines[first] - 1]), 0), 0
    while first - up > 0 and keys[first - up - 1] == keys[last - up - 1]:
        up += 1
        best = min(best, (_margin(text[lines[first - up] - 1]), up))
    return best[1]


def _margin(line: str) -> int:
    code = line.expandtabs()[7:]
    return len(code) - len(code.lstrip())


def _source_changes(name: str, old: Path, new: Path, fmt: str) -> list[Change]:
    a_text, a = _by_line(old, fmt)
    b_text, b = _by_line(new, fmt)
    a_lines, b_lines = sorted(a), sorted(b)
    a_keys, b_keys = ([tuple(t.key() for t in side[n]) for n in lines] for side, lines in ((a, a_lines), (b, b_lines)))
    out = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a_keys, b_keys, False).get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            up = _slide(b_keys, b_text, b_lines, j1, j2)
            i1, i2, j1, j2 = i1 - up, i2 - up, j1 - up, j2 - up
        elif tag == "delete":
            up = _slide(a_keys, a_text, a_lines, i1, i2)
            i1, i2, j1, j2 = i1 - up, i2 - up, j1 - up, j2 - up
        x = [t for n in a_lines[i1:i2] for t in a[n]]
        y = [t for n in b_lines[j1:j2] for t in b[n]]
        x_keys, y_keys = [t.key() for t in x], [t.key() for t in y]
        if x_keys == y_keys:
            continue  # the same words, laid out differently
        old_lines: set[int] = set()
        new_lines: set[int] = set()
        for kind, p1, p2, q1, q2 in SequenceMatcher(None, x_keys, y_keys, False).get_opcodes():
            if kind != "equal":
                old_lines |= {t.line for t in x[p1:p2]}
                new_lines |= {t.line for t in y[q1:q2]}
        # Where nothing was, the change goes after the line before.
        first = (a_lines[i1], a_lines[i2 - 1]) if i2 > i1 else (after := a_lines[i1 - 1] + 1 if i1 else 1, after - 1)
        second = (b_lines[j1], b_lines[j2 - 1]) if j2 > j1 else (after := b_lines[j1 - 1] + 1 if j1 else 1, after - 1)
        out.append(Change(name, first, second, a_text[first[0] - 1 : first[1]], b_text[second[0] - 1 : second[1]], old_lines, new_lines,
                          {t.text for t in x if t.kind == WORD}, {t.text for t in y if t.kind == WORD},
                          tuple(p - q for p, q in zip(_blocks(y), _blocks(x)))))
    return out


def renamed(old: Version, new: Version) -> dict[str, str]:
    """Old names and new ones, when that is all that changed. A statement that
    goes by names, such as MOVE CORRESPONDING, rules it out."""
    if old.files.keys() != new.files.keys():
        return {}
    added, removed = new.names.keys() - old.names.keys(), old.names.keys() - new.names.keys()
    names: dict[str, str] = {}
    for name, path in old.files.items():
        a, b = ([t for _, line in sorted(_by_line(p, old.project.fmt)[1].items()) for t in line] for p in (path, new.files[name]))
        if len(a) != len(b):
            return {}
        for x, y in zip(a, b):
            if x.kind == WORD and x.text in ("CORRESPONDING", "CORR"):
                return {}
            if x.key() == y.key() and x.text not in names:
                continue
            if x.kind != WORD or y.kind != WORD or x.text not in removed or y.text not in added or names.setdefault(x.text, y.text) != y.text:
                return {}
    return names if len(set(names.values())) == len(names) else {}


def same_lines(old: Path, new: Path, fmt: str) -> dict[int, int]:
    """Lines of the old source that are still there, and where they are now."""
    a, b = (_by_line(path, fmt)[1] for path in (old, new))
    a_lines, b_lines = sorted(a), sorted(b)
    a_keys, b_keys = ([tuple(t.key() for t in side[n]) for n in lines] for side, lines in ((a, a_lines), (b, b_lines)))
    out: dict[int, int] = {}
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a_keys, b_keys, False).get_opcodes():
        if tag == "equal":
            out.update(zip(a_lines[i1:i2], b_lines[j1:j2]))
        elif tag == "replace":  # perhaps the same words, laid out differently
            x, y = ([t for n in lines for t in side[n]] for side, lines in ((a, a_lines[i1:i2]), (b, b_lines[j1:j2])))
            if [t.key() for t in x] == [t.key() for t in y]:
                for t, u in zip(x, y):
                    out.setdefault(t.line, u.line)
    return out


def _blocks(tokens: list[Token]) -> tuple[int, ...]:
    count = [0, 0, 0]
    for t, after in zip(tokens, [*tokens[1:], None]):
        if t.kind != WORD:
            continue
        for k, verb in enumerate(("IF", "EVALUATE", "PERFORM")):
            if t.text == verb:
                count[k] += k < 2 or after is not None and after.text in ("UNTIL", "VARYING", "WITH", "TEST")
            elif t.text == "END-" + verb:
                count[k] -= 1
    return tuple(count)


def changes(old: Version, new: Version) -> list[Change]:
    """Every change, those of copybooks included, with what each needs."""
    out: list[Change] = []
    pairs = {name: (path, new.files[name]) for name, path in old.files.items() if name in new.files}
    for name, (a, b) in pairs.items():
        if a != b and a.read_bytes() != b.read_bytes():
            out += _source_changes(name, a, b, old.project.fmt)
    added, removed = new.names.keys() - old.names.keys(), old.names.keys() - new.names.keys()

    def holder(where: Line, side: str) -> int | None:
        for n, c in enumerate(out):
            first, last = getattr(c, side)
            if c.name == where[0] and first <= where[1] <= last:
                return n
        return None

    # A name that comes or goes ties together everything that mentions it: a
    # new counter makes no sense without the statement that sets it.
    for names, side, where in ((added, "new_words", new.names), (removed, "old_words", old.names)):
        for name in names:
            users = {n for n, c in enumerate(out) if name in getattr(c, side)}
            if holder(where[name], side[:3]) is not None:
                for n in users:
                    out[n].needs |= users - {n}
    # A block opened by one change is closed by another one.
    left = [n for n, c in enumerate(out) if any(c.open)]
    while left:
        group, total = [left[0]], out[left[0]].open
        for m in left[1:]:
            if out[m].name != out[left[0]].name:
                break
            group.append(m)
            total = tuple(p + q for p, q in zip(total, out[m].open))
            if not any(total):
                break
        if len(group) > 1 and not any(total):
            for n in group:
                out[n].needs |= set(group) - {n}
            left = [n for n in left if n not in group]
        else:
            left.pop(0)
    grown = True
    while grown:
        grown = False
        for n, c in enumerate(out):
            more = c.needs.union(*(out[m].needs for m in c.needs)) - {n}
            grown |= more != c.needs
            c.needs = more
    return out


def units(old: Version, new: Version, every: list[Change]) -> list[list[int]]:
    """Changes to look at one by one, each with those it needs."""
    added = new.names.keys() - old.names.keys()
    out: list[list[int]] = []
    covered: set[int] = set()
    for n, c in enumerate(every):
        together = sorted({n, *c.needs})
        only_declares = not c.old_text and any(new.names[x][0] == c.name and c.new[0] <= new.names[x][1] <= c.new[1] for x in c.new_words & added) and any(
            n in other.needs for other in every)
        if not only_declares and together not in out:
            out.append(together)
            covered |= set(together)
    # A change that only comes with a larger one is not looked at twice.
    out = [u for u in out if not any(set(u) < set(v) and all(set(v) <= {m, *every[m].needs} for m in u) for v in out)]
    return out or ([list(range(len(every)))] if every else [])


def apply(old: Version, new: Version, picked: list[Change], folder: Path) -> Project:
    """The old version with some of the changes."""
    folder.mkdir(parents=True, exist_ok=True)
    a, b = old.project, new.project
    by_name: dict[str, list[Change]] = {old.main: []}
    for c in picked:
        by_name.setdefault(c.name, []).append(c)
    for name, mine in by_name.items():
        text = content(old.files[name]).split("\n")
        for c in sorted(mine, key=lambda c: -c.old[0]):
            text[c.old[0] - 1 : c.old[1]] = c.new_text
        target = old.files[name].name if old.files[name].suffix.lower() != ".bms" else old.files[name].stem + ".cpy"
        (folder / target).write_text("\n".join(text), encoding="latin-1")
    parents = [a.source.resolve().parent], [b.source.resolve().parent]
    return Project(folder / old.files[old.main].name, [folder, *a.copy_dirs, *parents[0], *b.copy_dirs, *parents[1]],
                   [*parents[0], *a.library, *parents[1], *b.library], a.dialect, a.fmt).load()


# --------------------------------------------------------------------------
# From lines to statements
# --------------------------------------------------------------------------


def names_in(x: Any) -> Iterator[str]:
    """Names used by a statement, those of nested statements left out."""
    if isinstance(x, Stmt):
        return
    if isinstance(x, CondName):
        x = x.ref
    if isinstance(x, (Ref, ProcRef)):
        yield x.name
        if isinstance(x, ProcRef):
            return
    if isinstance(x, dict):
        for v in x.values():
            yield from names_in(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from names_in(v)
    elif is_dataclass(x) and not isinstance(x, type):
        for f in fields(x):
            if f.name != "item":
                yield from names_in(getattr(x, f.name))


def own_lines(version: Version, s: Stmt, tokens: list[Token]) -> set[Line]:
    inner = sorted(x.span for block in sub_blocks(s) for x in block)
    out, at = set(), s.span[0]
    for first, last in (*inner, (s.span[1], s.span[1])):
        out |= {(version.stem(t.file), t.line) for t in tokens[at:first]}
        at = max(at, last)
    return out


def touched(version: Version, lines: set[Line]) -> set[int]:
    """Statements on these lines, and those that use data declared there."""
    out: set[int] = set()
    for p in every_program(version.project.programs):
        names: set[str] = set()
        every = sorted(entries(p), key=lambda e: (e.file, e.line))
        for e, after in zip(every, [*every[1:], None]):
            end = after.line if after is not None and after.file == e.file else e.line + 1
            if any((version.stem(e.file), n) in lines for n in range(e.line, max(end, e.line + 1))):
                while e.parent is not None and not e.name:
                    e = e.parent
                names.add(e.name)
        for s in (s for q in p.paragraphs for sentence in q.sentences for s in all_statements(sentence.body)):
            if own_lines(version, s, p.tokens) & lines or names and not names.isdisjoint(names_in(s.a)):
                out.add(s.id)
    return out
