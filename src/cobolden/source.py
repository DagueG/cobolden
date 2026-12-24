"""COBOL source reading: reference format, continuation, COPY and REPLACE.

The output of this module is a flat list of tokens. Every token remembers the
file and line it came from, because coverage and reports are expressed in terms
of the source the user wrote, not of the expanded text.

Text words are split finely (``:``, ``(`` and ``)`` are always separate) and
each one records whether it touched the previous word (``glued``). That is what
makes ``==:TAG:==`` replacements and PICTURE strings work without a second,
context dependent lexer: glued pieces are simply joined back when needed.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from pathlib import Path

WORD, NUM, STR, OP, DOT, PSEUDO = "word", "num", "str", "op", "dot", "pseudo"

_WORD_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_DIGITS = frozenset("0123456789")
# Paragraphs of the IDENTIFICATION DIVISION whose contents are free text.
_COMMENT_ENTRIES = ("AUTHOR", "INSTALLATION", "DATE-WRITTEN", "DATE-COMPILED", "SECURITY", "REMARKS")
_COPY_SUFFIXES = ("", ".cpy", ".CPY", ".dcl", ".DCL", ".copy", ".inc"), (".cbl", ".CBL", ".cob", ".COB")


# Members IBM ships with CICS and DB2, for programs that need them.
IBM_MEMBERS = Path(__file__).parent / "ibm"


class SourceError(Exception):
    def __init__(self, message: str, file: str = "", line: int = 0):
        super().__init__(f"{file}:{line}: {message}" if file else message)
        self.file, self.line = file, line


@dataclass(frozen=True, slots=True)
class Token:
    kind: str
    text: str  # upper-cased for words, decoded contents for literals
    file: str
    line: int
    glued: bool = False  # no separator between this token and the previous one
    prefix: str = ""  # literal prefix: X, N, Z, H...
    comma: bool = False  # a separator comma or semicolon came before this token

    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.text, self.prefix)


# --------------------------------------------------------------------------
# Reference format
# --------------------------------------------------------------------------


@dataclass(slots=True)
class Text:
    """Program text after removing the reference format, with a line map."""

    chars: str
    starts: list[int]
    lines: list[int]
    file: str

    def line_at(self, offset: int) -> int:
        return self.lines[max(0, bisect_right(self.starts, offset) - 1)]


def _open_quote(text: str, quote: str) -> tuple[str, int]:
    """Scan a line; return the quote still open at its end and where an inline
    ``*>`` comment starts (or the length of the line)."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c == "*" and text.startswith("*>", i):
            return "", i
        i += 1
    return quote, n


def detect_format(raw: str) -> str:
    """Fixed unless the file says otherwise or cannot be fixed format."""
    fixed = free = 0
    for line in raw.splitlines()[:400]:
        if ">>SOURCE" in line.upper():
            return "free" if "FREE" in line.upper() else "fixed"
        s = line.rstrip()
        if not s:
            continue
        if len(s) > 6 and s[6] in "*/" and not s[:6].strip("0123456789 "):
            fixed += 2
        head = s.lstrip().upper()
        if head.startswith(("IDENTIFICATION DIVISION", "ID DIVISION", "PROGRAM-ID", "PROCEDURE DIVISION")):
            col = len(s) - len(s.lstrip())
            free += 5 if col < 7 else 0
            fixed += 5 if col >= 7 else 0
        if s.startswith("*>"):
            free += 1
        if len(s) > 6 and s[:6].isdigit():
            fixed += 1
    return "free" if free > fixed else "fixed"


def _without_options(raw: str) -> str:
    """Compiler options, CBL or PROCESS, may start in any column."""
    lines = raw.split("\n")
    for n, line in enumerate(lines[:60]):
        words = line.lstrip("0123456789 \t").upper().split(None, 1)
        if words and words[0].startswith(("ID", "PROGRAM-ID")):
            break
        if words and words[0] in ("CBL", "PROCESS"):
            lines[n] = ""
    return "\n".join(lines)


def strip_format(raw: str, file: str, fmt: str = "auto", debugging: bool = False) -> Text:
    raw = _without_options(raw)
    if fmt == "auto":
        fmt = detect_format(raw)
    out: list[str] = []
    starts: list[int] = []
    lines: list[int] = []
    size = 0
    quote = ""

    def emit(piece: str, number: int) -> None:
        nonlocal size
        starts.append(size)
        lines.append(number)
        out.append(piece)
        size += len(piece)

    def unterminate() -> None:
        """Drop the newline that ended the previous line."""
        nonlocal size
        if out and out[-1].endswith("\n"):
            out[-1] = out[-1][:-1]
            size -= 1

    heading = skipping = False
    for number, line in enumerate(raw.split("\n"), 1):
        tabbed = "\t" in line
        line = line.rstrip("\r\x1a").expandtabs(8)
        area = (line if fmt == "free" else line[7:72]).upper()
        first = area.split(None, 1)[0].rstrip(".") if area.strip() else ""
        if first in ("IDENTIFICATION", "ID") and "DIVISION" in area and (fmt == "free" or not heading or area[:4].strip()):
            heading, skipping = True, False
        elif heading and first in ("ENVIRONMENT", "DATA", "PROCEDURE") and "DIVISION" in area:
            heading = skipping = False
        elif heading and line[6:7] not in ("*", "/"):
            if first in _COMMENT_ENTRIES and (fmt == "free" or area[:4].strip()):
                skipping = True
            elif skipping and first and (first == "PROGRAM-ID" or (fmt != "free" and area[:4].strip())):
                skipping = False
            if skipping:
                continue
        if fmt == "free":
            if line.lstrip().startswith(">>"):
                continue
            quote, end = _open_quote(line, "")
            emit(line[:end] + "\n", number)
            continue
        indicator = line[6:7]
        if indicator in ("*", "/", "$") or (indicator in "Dd" and indicator and not debugging):
            continue
        if line[7:].lstrip().startswith(">>"):
            continue
        # Tabs come from a PC editor, where column 72 means nothing.
        body = line[7:] if tabbed else line[7:72]
        if indicator == "-":
            stripped = body.lstrip()
            unterminate()
            if not quote and stripped[:2] in ('""', "''") and out and out[-1].endswith(stripped[0]):
                # An escaped quote split across the two lines.
                quote = stripped[0]
            if quote:
                if stripped[:1] == quote:
                    body = stripped[1:]
                else:
                    body = stripped
                quote, end = _open_quote(body, quote)
            else:
                while out and out[-1] != out[-1].rstrip(" "):
                    size -= len(out[-1]) - len(out[-1].rstrip(" "))
                    out[-1] = out[-1].rstrip(" ")
                    if out[-1]:
                        break
                body = stripped
                quote, end = _open_quote(body, "")
        else:
            quote, end = _open_quote(body, "")
        body = body[:end]
        if quote:
            body = body.ljust(65) if indicator != "-" else body + " " * max(0, 72 - len(line))
        emit(body + "\n", number)
    return Text("".join(out), starts, lines, file)


# --------------------------------------------------------------------------
# Lexer
# --------------------------------------------------------------------------


def lex(text: Text) -> list[Token]:
    s, n, file = text.chars, len(text.chars), text.file
    out: list[Token] = []
    i = 0
    glued = False
    seen = 0  # tokens already emitted when the last separator comma was read
    comma = False

    def flag() -> None:
        """Mark the token that follows a separator comma."""
        nonlocal comma
        if comma and len(out) > seen:
            out[seen] = replace(out[seen], comma=True)
            comma = False

    while i < n:
        flag()
        c = s[i]
        if c in " \n\t\f":
            glued = False
            i += 1
            continue
        nxt = s[i + 1] if i + 1 < n else " "
        if c in ",;" and nxt in " \n\t":
            glued = False
            comma, seen = True, len(out)
            i += 1
            continue
        line = text.line_at(i)
        if c == "." and nxt in " \n\t":
            out.append(Token(DOT, ".", file, line, glued))
            glued = False
            i += 1
            continue
        if c in "\"'":
            i, value = _literal(s, i, text)
            prefix = ""
            if glued and out and out[-1].kind == WORD and out[-1].text in ("X", "N", "Z", "H", "B", "G", "NX", "BX"):
                prefix = out[-1].text
                glued = out[-1].glued
                out.pop()
            if prefix == "X":
                try:
                    value = bytes.fromhex(value).decode("latin-1")
                except ValueError as exc:
                    raise SourceError(f"bad hexadecimal literal {value!r}", file, line) from exc
            out.append(Token(STR, value, file, line, glued, prefix))
            glued = True
            continue
        if c == "=" and nxt == "=":
            end = s.find("==", i + 2)
            if end < 0:
                raise SourceError("unterminated pseudo-text", file, line)
            out.append(Token(PSEUDO, s[i + 2 : end], file, line, glued))
            i = end + 2
            glued = True
            continue
        if c in _DIGITS or (c == "." and nxt in _DIGITS):
            j = i
            while j < n and (s[j] in _WORD_CHARS or (s[j] == "." and j + 1 < n and s[j + 1] in _DIGITS)):
                j += 1
            word = s[i:j]
            plain = word.replace(".", "", 1)
            kind = NUM if plain.isdigit() else WORD
            out.append(Token(kind, word.upper(), file, line, glued))
            i, glued = j, True
            continue
        if c in _WORD_CHARS and c != "-":
            j = i
            while j < n and s[j] in _WORD_CHARS:
                j += 1
            out.append(Token(WORD, s[i:j].upper(), file, line, glued))
            i, glued = j, True
            continue
        two = s[i : i + 2]
        if two in ("**", "<=", ">=", "<>"):
            out.append(Token(OP, two, file, line, glued))
            i += 2
        else:
            out.append(Token(OP, c, file, line, glued))
            i += 1
        glued = True
    flag()
    return out


def _literal(s: str, i: int, text: Text) -> tuple[int, str]:
    quote, start, n = s[i], i, len(s)
    i += 1
    parts: list[str] = []
    while True:
        end = s.find(quote, i)
        if end < 0 or "\n" in s[i:end]:
            raise SourceError("unterminated literal", text.file, text.line_at(start))
        parts.append(s[i:end])
        if end + 1 < n and s[end + 1] == quote:
            parts.append(quote)
            i = end + 2
            continue
        return end + 1, "".join(parts)


# --------------------------------------------------------------------------
# COPY and REPLACE
# --------------------------------------------------------------------------


@dataclass(slots=True)
class Rule:
    old: list[Token]
    new: list[Token]
    mode: str = ""  # "", LEADING or TRAILING


class Preprocessor:
    def __init__(self, copy_dirs: list[Path] = (), fmt: str = "auto", debugging: bool = False):
        self.copy_dirs = [Path(d) for d in copy_dirs]
        self.fmt = fmt
        self.debugging = debugging
        self.missing: list[str] = []
        self.used: list[Path] = []

    # -- entry points ------------------------------------------------------

    def file(self, path: Path | str) -> list[Token]:
        path = Path(path)
        dirs = self.copy_dirs
        self.copy_dirs = [path.parent, *dirs]
        try:
            raw = path.read_text(encoding="latin-1")
            debugging = self.debugging or _debugging_mode(raw)
            tokens = lex(strip_format(raw, str(path), self.fmt, debugging))
            return join_glued(self._replace(self._copy(tokens, (path,))))
        finally:
            self.copy_dirs = dirs

    # -- COPY --------------------------------------------------------------

    def _find(self, name: str, library: str, stack: tuple[Path, ...] = ()) -> Path | None:
        for base, suffixes in ((b, x) for x in _COPY_SUFFIXES for b in (*self.copy_dirs, IBM_MEMBERS)):
            for folder in ([base / library, base / library.lower(), base] if library else [base]):
                for stem in dict.fromkeys((name, name.upper(), name.lower())):
                    for suffix in suffixes:
                        candidate = folder / (stem + suffix)
                        if candidate.is_file() and candidate not in stack:
                            return candidate
        return None

    def _copy(self, tokens: list[Token], stack: tuple[Path, ...]) -> list[Token]:
        out: list[Token] = []
        i, n = 0, len(tokens)
        while i < n:
            t = tokens[i]
            if t.kind == WORD and t.text == "EXEC" and [x.text for x in tokens[i + 1 : i + 3]] == ["SQL", "INCLUDE"]:
                name = tokens[i + 3].text
                i += 5
                if i < n and tokens[i].kind == DOT:
                    i += 1
                out.extend(self._member(name, "", t, [], stack))
                continue
            if t.kind != WORD or t.text != "COPY" or not _starts_copy(tokens, i):
                out.append(t)
                i += 1
                continue
            name = tokens[i + 1].text
            i += 2
            library = ""
            if i < n and tokens[i].kind == WORD and tokens[i].text in ("OF", "IN"):
                library = tokens[i + 1].text
                i += 2
            if i < n and tokens[i].text == "SUPPRESS":
                i += 1
                if i < n and tokens[i].text == "PRINTING":
                    i += 1
            rules: list[Rule] = []
            if i < n and tokens[i].kind == WORD and tokens[i].text == "REPLACING":
                i, rules = self._rules(tokens, i + 1, stop=DOT)
            if i >= n or tokens[i].kind != DOT:
                raise SourceError("COPY is not ended by a period", t.file, t.line)
            i += 1
            out.extend(self._member(name, library, t, rules, stack))
        return out

    def _member(self, name: str, library: str, t: Token, rules: list[Rule], stack: tuple[Path, ...]) -> list[Token]:
        path = self._find(name, library, stack)
        if path is None:
            from .bms import copybook, find

            screen = find(name, self.copy_dirs)
            if screen is not None:
                self.used.append(screen)
                inner = lex(strip_format(copybook(screen.read_text(encoding="latin-1")), str(screen), "fixed"))
                return apply_rules(inner, rules) if rules else inner
        if path is None and self._find(name, library) is not None:
            raise SourceError(f"copybook {name} copies itself", t.file, t.line)
        if path is None:
            self.missing.append(name)
            raise SourceError(f"copybook {name} not found", t.file, t.line)
        self.used.append(path)
        raw = path.read_text(encoding="latin-1")
        inner = lex(strip_format(raw, str(path), "fixed" if path.parent == IBM_MEMBERS else self.fmt, self.debugging))
        inner = self._copy(inner, (*stack, path))
        return apply_rules(inner, rules) if rules else inner

    # -- REPLACE -----------------------------------------------------------

    def _replace(self, tokens: list[Token]) -> list[Token]:
        out: list[Token] = []
        rules: list[Rule] = []
        pending: list[Token] = []
        i, n = 0, len(tokens)

        def flush() -> None:
            out.extend(apply_rules(pending, rules) if rules else pending)
            pending.clear()

        while i < n:
            t = tokens[i]
            if t.kind == WORD and t.text == "REPLACE" and i + 1 < n:
                following = tokens[i + 1]
                if following.kind == WORD and following.text == "OFF":
                    flush()
                    rules = []
                    i += 2
                    if i < n and tokens[i].kind == DOT:
                        i += 1
                    continue
                if following.kind == PSEUDO or following.text in ("LEADING", "TRAILING", "ALSO"):
                    flush()
                    i, rules = self._rules(tokens, i + 1, stop=DOT)
                    i += 1
                    continue
            pending.append(t)
            i += 1
        flush()
        return out

    def _rules(self, tokens: list[Token], i: int, stop: str) -> tuple[int, list[Rule]]:
        rules: list[Rule] = []
        n = len(tokens)
        while i < n and tokens[i].kind != stop:
            mode = ""
            if tokens[i].kind == WORD and tokens[i].text in ("LEADING", "TRAILING") and tokens[i + 1].kind == PSEUDO:
                mode = tokens[i].text
                i += 1
            i, old = self._operand(tokens, i)
            if i >= n or tokens[i].text != "BY":
                raise SourceError("BY expected in REPLACING", tokens[i - 1].file, tokens[i - 1].line)
            i, new = self._operand(tokens, i + 1)
            rules.append(Rule(old, new, mode))
        return i, rules

    def _operand(self, tokens: list[Token], i: int) -> tuple[int, list[Token]]:
        t = tokens[i]
        if t.kind == PSEUDO:
            text = Text(t.text + "\n", [0], [t.line], t.file)
            return i + 1, lex(text)
        # identifier (with qualification, subscripts), literal or word
        out = [t]
        i += 1
        if t.kind == OP and t.text in "+-" and i < len(tokens) and tokens[i].kind == NUM:
            out.append(tokens[i])
            return i + 1, out
        while i < len(tokens):
            if tokens[i].kind == WORD and tokens[i].text in ("OF", "IN"):
                out += tokens[i : i + 2]
                i += 2
            elif tokens[i].kind == OP and tokens[i].text == "(":
                depth = 0
                while i < len(tokens):
                    depth += {"(": 1, ")": -1}.get(tokens[i].text, 0) if tokens[i].kind == OP else 0
                    out.append(tokens[i])
                    i += 1
                    if depth == 0:
                        break
            else:
                break
        return i, out


def _debugging_mode(raw: str) -> bool:
    head = raw[:200_000].upper()
    pos = head.find("DEBUGGING MODE")
    if pos < 0:
        return False
    line_start = head.rfind("\n", 0, pos) + 1
    return head[line_start + 6 : line_start + 7] not in ("*", "/")


def _starts_copy(tokens: list[Token], i: int) -> bool:
    return i + 1 < len(tokens) and tokens[i + 1].kind in (WORD, STR, NUM)


def apply_rules(tokens: list[Token], rules: list[Rule]) -> list[Token]:
    out: list[Token] = []
    i, n = 0, len(tokens)
    while i < n:
        for rule in rules:
            if rule.mode:
                t = tokens[i]
                old = "".join(x.text for x in rule.old)
                new = "".join(x.text for x in rule.new)
                if t.kind == WORD and old:
                    if rule.mode == "LEADING" and t.text.startswith(old):
                        out.append(replace(t, text=new + t.text[len(old) :]))
                        i += 1
                        break
                    if rule.mode == "TRAILING" and t.text.endswith(old):
                        out.append(replace(t, text=t.text[: -len(old)] + new))
                        i += 1
                        break
                continue
            size = len(rule.old)
            if size and i + size <= n and all(
                tokens[i + k].key() == rule.old[k].key() for k in range(size)
            ):
                at = tokens[i]
                for k, new in enumerate(rule.new):
                    glued = at.glued if k == 0 else new.glued
                    out.append(replace(new, file=at.file, line=at.line, glued=glued))
                if not rule.new and i + size < n and at.glued != tokens[i + size].glued:
                    tokens[i + size] = replace(tokens[i + size], glued=at.glued and tokens[i + size].glued)
                i += size
                break
        else:
            out.append(tokens[i])
            i += 1
    return out


def join_glued(tokens: list[Token]) -> list[Token]:
    """Join words split by a partial replacement: ``WS`` + ``-NAME``."""
    out: list[Token] = []
    i, n = 0, len(tokens)
    while i < n:
        t = tokens[i]
        if out and t.glued and out[-1].kind in (WORD, NUM):
            last = out[-1]
            if t.kind == WORD or (t.kind == NUM and last.kind == WORD):
                out[-1] = replace(last, kind=WORD, text=last.text + t.text)
                i += 1
                continue
            if t.kind == OP and t.text == "-" and i + 1 < n and tokens[i + 1].glued and tokens[i + 1].kind in (WORD, NUM):
                if last.kind == WORD:
                    out[-1] = replace(last, text=last.text + "-" + tokens[i + 1].text)
                    i += 2
                    continue
        out.append(t)
        i += 1
    return out
