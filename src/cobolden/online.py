"""Rewriting of programs that contain EXEC CICS or EXEC SQL.

``add_interface`` does what the CICS translator does to the data division.
``emit`` writes the program back as plain COBOL for GnuCOBOL, each EXEC being
a CALL to a routine that replays the recorded answers of the test case.
"""

from __future__ import annotations

import zlib
from pathlib import Path
from typing import Any

from .ast import AddressOf, Bin, Func, LengthOf, Neg, Num, Program, Ref, Stmt, Str
from .source import DOT, NUM, OP, PSEUDO, STR, WORD, Preprocessor, Token

LEAVE_CODE = 99  # RETURN-CODE of the replay routine when the task ends there


def mark(command: str) -> int:
    """Number that identifies a kind of EXEC in the replay. It depends on the
    command alone, so a suite survives changes elsewhere in the program."""
    return zlib.crc32(command.encode()) % 100000


def _tokens(text: str, at: Token) -> list[Token]:
    from .source import Text, lex

    return lex(Text(text + "\n", [0], [at.line], at.file))


def uses(tokens: list[Token], kind: str) -> bool:
    return any(t.text == "EXEC" and t.kind == WORD and tokens[i + 1].text == kind for i, t in enumerate(tokens[:-1]))


def add_interface(tokens: list[Token]) -> list[Token]:
    if uses(tokens, "DLI") and not any(t.kind == WORD and t.text == "DIBSTAT" and tokens[i - 1].kind == NUM for i, t in enumerate(tokens)):
        at = next((i for i, t in enumerate(tokens) if t.text == "WORKING-STORAGE" and tokens[i + 1].text == "SECTION"), -1)
        if at >= 0:
            from .source import IBM_MEMBERS

            tokens = [*tokens[: at + 3], *Preprocessor(fmt="fixed").file(IBM_MEMBERS / "DLZDIB.cpy"), *tokens[at + 3 :]]
    if not uses(tokens, "CICS"):
        return tokens
    from .source import IBM_MEMBERS

    def find(*words: str) -> int:
        for i in range(len(tokens) - len(words)):
            if all(tokens[i + k].kind in (WORD, DOT) and tokens[i + k].text == w for k, w in enumerate(words)):
                return i
        return -1

    out = list(tokens)
    has_area = any(t.kind == WORD and t.text == "DFHCOMMAREA" and out[i - 1].kind == NUM for i, t in enumerate(out))
    procedure = find("PROCEDURE", "DIVISION")
    at = out[procedure]
    if out[procedure + 2].kind == DOT:
        out[procedure + 2 : procedure + 2] = _tokens("USING DFHEIBLK DFHCOMMAREA", at)
    block = Preprocessor(fmt="fixed").file(IBM_MEMBERS / "DFHEIBLK.cpy")
    if not has_area:
        block = block + _tokens("01 DFHCOMMAREA PIC X.", at)
    linkage = find("LINKAGE", "SECTION", ".")
    if linkage >= 0:
        out[linkage + 3 : linkage + 3] = block
    else:
        out[procedure:procedure] = _tokens("LINKAGE SECTION.", at) + block
    return out


# --------------------------------------------------------------------------
# Areas of an EXEC: what it reads and what it writes
# --------------------------------------------------------------------------

RECEIVES = {
    "RECEIVE MAP": ("INTO",), "READ": ("INTO", "LENGTH", "RIDFLD"), "READNEXT": ("INTO", "LENGTH", "RIDFLD"),
    "READPREV": ("INTO", "LENGTH", "RIDFLD"), "ASKTIME": ("ABSTIME",), "RETRIEVE": ("INTO", "LENGTH"), "READQ TS": ("INTO", "LENGTH"),
    "READQ TD": ("INTO", "LENGTH"), "RECEIVE": ("INTO", "LENGTH"), "LINK": ("COMMAREA",),
    "ASSIGN": ("APPLID", "SYSID", "USERID", "FACILITY", "ABCODE", "PROGRAM"),
    "FORMATTIME": ("YYYYMMDD", "MMDDYYYY", "DDMMYYYY", "MMDDYY", "YYMMDD", "DDMMYY", "YYDDD", "YYYYDDD", "TIME", "MILLISECONDS", "DAYOFWEEK"),
}
SHOWS = ("FROM", "COMMAREA", "RIDFLD", "DATASET", "FILE", "PROGRAM", "TRANSID", "QUEUE", "ABCODE", "LENGTH", "KEYLENGTH", "MAP", "MAPSET",
         "CURSOR", "ABSTIME")


def areas(s: Stmt) -> list[tuple[str, Any, bool]]:
    """(option, reference, receives) for every storage area of an EXEC, in the
    order both sides of the replay use."""
    a = s.a
    out: list[tuple[str, Any, bool]] = []
    if a["kind"] == "SQL":
        out += [("in", r, False) for r in a["inputs"]]
        out += [("out", r, True) for r in a["outputs"]]
        if a["command"].split()[0] != "DECLARE":
            out.append(("SQLCODE", Ref("SQLCODE"), True))
        return out
    if a["kind"] == "DLI":
        return [*(("in", r, False) for r in a["inputs"]), *(("out", r, True) for r in a["outputs"]), ("DIBSTAT", Ref("DIBSTAT"), True)]
    receives = RECEIVES.get(a["command"], ())
    for name, value in a["options"].items():
        if isinstance(value, Ref) and (name in receives or name in SHOWS):
            out.append((name, value, name in receives))
        elif name in ("RESP", "RESP2") and isinstance(value, Ref):
            out.append((name, value, True))
    out.append(("EIBRESP", Ref("EIBRESP"), True))
    return out


# --------------------------------------------------------------------------
# Writing the program back
# --------------------------------------------------------------------------


def _text(t: Token) -> str:
    if t.kind == STR:
        if t.prefix == "X" or any(ord(c) < 32 or ord(c) > 126 for c in t.text):
            return 'X"' + t.text.encode("latin-1").hex().upper() + '"'
        return '"' + t.text.replace('"', '""') + '"'
    if t.kind == PSEUDO:
        return "==" + t.text + "=="
    return t.text


def reference_text(e: Any) -> str:
    if isinstance(e, Ref):
        out = " OF ".join((e.name, *e.quals))
        if e.subs:
            out += " (" + " ".join(reference_text(x) for x in e.subs) + ")"
        if e.refmod:
            length = "" if e.refmod[1] is None else " " + reference_text(e.refmod[1])
            out += " (" + reference_text(e.refmod[0]) + " :" + length + ")"
        return out
    if isinstance(e, Num):
        return e.text
    if isinstance(e, Str):
        return '"' + e.value + '"'
    if isinstance(e, Bin):
        return f"({reference_text(e.left)} {e.op} {reference_text(e.right)})"
    if isinstance(e, Neg):
        return "(- " + reference_text(e.value) + ")"
    if isinstance(e, LengthOf):
        return "LENGTH OF " + reference_text(e.value)
    if isinstance(e, Func):
        return f"FUNCTION {e.name} ({' '.join(reference_text(x) for x in e.args)})"
    if isinstance(e, AddressOf):
        return "ADDRESS OF " + reference_text(e.value)
    raise TypeError(type(e).__name__)


def labels(statements: list[Stmt]) -> list[Any]:
    """Every paragraph an EXEC may jump to."""
    out: list[Any] = []
    for s in statements:
        if s.verb == "EXEC" and s.a["kind"] == "CICS" and s.a["command"].startswith("HANDLE"):
            for value in s.a["options"].values():
                if value is not None and value.name not in [x.name for x in out]:
                    out.append(value)
    return out


def emit(tokens: list[Token], program: Program, statements: list[Stmt]) -> tuple[str, list[tuple[str, int]]]:
    """Free format COBOL, and for each of its lines the original position."""
    from .parser import RESPONSES

    execs = sorted((s for s in statements if s.verb == "EXEC"), key=lambda s: s.id)
    jumps = labels(statements)
    lines: list[str] = []
    where: list[tuple[str, int]] = []
    current = ""
    position = ("", -1)

    def flush() -> None:
        nonlocal current
        if current:
            lines.append(current)
            where.append(position)
            current = ""

    i, k, n = 0, 0, len(tokens)
    in_procedure = False
    while i < n:
        t = tokens[i]
        here = (t.file, t.line)
        if here != position or len(current) > 200:
            flush()
            position = here
        if t.kind == WORD and t.text == "PROCEDURE" and tokens[i + 1].text == "DIVISION":
            in_procedure = True
        if t.kind == WORD and t.text == "EXEC":
            end = i
            while tokens[end].text != "END-EXEC":
                end += 1
            if in_procedure:
                s = execs[k]
                k += 1
                for piece in _call(s, jumps):
                    current += " " + piece
                    flush()
            i = end + 1
            if not in_procedure and i < n and tokens[i].kind == DOT:
                i += 1
            continue
        if t.kind == WORD and t.text == "DFHRESP" and tokens[i + 1].text == "(":
            current += " " + str(RESPONSES[tokens[i + 2].text])
            i += 4
            continue
        if t.comma:
            current += ","
        current += _text(t) if t.glued and current else " " + _text(t)
        i += 1
    flush()
    return "\n".join(lines) + "\n", where


def _call(s: Stmt, jumps: list[Any]) -> list[str]:
    if s.a["kind"] == "SQL" and s.a["command"].startswith("DECLARE"):
        return ["CONTINUE"]
    number = mark(f"{s.a['kind']} {s.a['command']}")
    out = [f'CALL "CTEXEC" USING BY CONTENT "{number:05}" BY REFERENCE']
    out += [reference_text(ref) for _, ref, _ in areas(s)]
    if s.a["kind"] == "CICS":
        if jumps:
            out.append("GO TO " + " ".join(x.name + (f" OF {x.section}" if x.section else "") for x in jumps) + " DEPENDING ON RETURN-CODE")
        out.append(f"IF RETURN-CODE = {LEAVE_CODE} GOBACK END-IF")
    return out


def translate(source: Path, copy_dirs: list[Path], program: Program, statements: list[Stmt], fmt: str = "auto") -> tuple[str, list[tuple[str, int]]]:
    from .parser import read_tokens

    return emit(read_tokens(source, copy_dirs, fmt), program, statements)


_ = (OP, NUM)
