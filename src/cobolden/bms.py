"""Screen maps: the copybook CICS makes from a BMS source.

A repository often has the map and not the copybook, which is a product of
the build. This writes it, as the assembler does with TYPE=DSECT.
"""

from __future__ import annotations

import re
from pathlib import Path

LETTERS = {"COLOR": "C", "PS": "P", "HILIGHT": "H", "VALIDN": "V", "OUTLINE": "U", "SOSI": "M", "TRANSP": "T"}


def statements(text: str) -> list[tuple[str, str, str]]:
    """(label, operation, operands) of each macro."""
    out = []
    lines = text.replace("\r", "").split("\n")
    n = 0
    while n < len(lines):
        line = lines[n].ljust(72)
        n += 1
        if line[0] == "*" or not line[:71].strip():
            continue
        whole, more = line[:71], line[71] != " "
        while more and n < len(lines):
            line = lines[n].ljust(72)
            n += 1
            # Operands stop at the first blank; a literal goes on to the margin.
            whole = (whole if _quoted(whole) else whole.rstrip()) + line[15:71]
            more = line[71] != " "
        m = re.match(r"(\S*)\s+(\S+)\s*(.*)", whole)
        if m:
            out.append((m.group(1).upper(), m.group(2).upper(), m.group(3)))
    return out


def _quoted(text: str) -> bool:
    return text.count("'") % 2 == 1


def operands(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    depth, quoted, start = 0, False, 0
    parts = []
    for k, c in enumerate(text):
        if c == "'":
            quoted = not quoted
        elif not quoted:
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            elif c == "," and depth == 0:
                parts.append(text[start:k])
                start = k + 1
            elif c == " ":
                parts.append(text[start:k])
                start = len(text)
                break
    parts.append(text[start:])
    for p in parts:
        name, eq, value = p.partition("=")
        if eq:
            out[name.strip().upper()] = value.strip()
    return out


def _list(value: str) -> list[str]:
    return [x.strip().upper() for x in value.strip("()").split(",") if x.strip()]


def copybook(text: str) -> str:
    """The symbolic description of every map of a mapset."""
    mapset: dict[str, str] = {}
    out: list[str] = []
    name, options, fields = "", dict[str, str](), list[tuple[str, dict[str, str]]]()

    def flush() -> None:
        if name:
            out.extend(_one(name, {**mapset, **options}, fields))

    for label, operation, rest in statements(text):
        given = operands(rest)
        if operation == "DFHMSD":
            if given.get("TYPE", "").upper() == "FINAL":
                break
            mapset = given
        elif operation == "DFHMDI":
            flush()
            name, options, fields = label, given, []
        elif operation == "DFHMDF" and label:
            fields.append((label, given))
    flush()
    return "".join(f"{line}\n" for line in out)


def _one(name: str, options: dict[str, str], fields: list[tuple[str, dict[str, str]]]) -> list[str]:
    extended = options.get("EXTATT", "").upper() == "YES"
    wanted = _list(options["DSATTS"]) if "DSATTS" in options else ["COLOR", "HILIGHT", "PS", "VALIDN"] if extended else []
    letters = [x for k, x in LETTERS.items() if k in wanted]
    mode = options.get("MODE", "OUT").upper()
    head = ["           02  FILLER PIC X(12)."] if options.get("TIOAPFX", "").upper() == "YES" else []
    inward = [f"       01  {name}I.", *head]
    outward = [f"       01  {name}O" + (f" REDEFINES {name}I." if mode == "INOUT" else "."), *head]
    groups: set[str] = set()
    for label, given in fields:
        length = int(given.get("LENGTH", "1"))
        occurs = int(given.get("OCCURS", "0"))
        level = "02"
        group = given.get("GRPNAME", "").upper()
        if group:
            level = "03"
            if group not in groups:
                groups.add(group)
                inward.append(f"           02  {group}I.")
                outward.append(f"           02  {group}O.")
        if occurs:
            inward.append(f"           {level}  {label}D OCCURS {occurs} TIMES.")
            outward.append(f"           {level}  DFHMS{len(outward)} OCCURS {occurs} TIMES.")
            level = f"{int(level) + 1:02}"
        deeper = f"{int(level) + 1:02}"
        inward += [f"           {level}  {label}L    COMP  PIC  S9(4).", f"           {level}  {label}F    PICTURE X.",
                   f"           {level}  FILLER REDEFINES {label}F.", f"             {deeper} {label}A    PICTURE X."]
        if letters:
            inward.append(f"           {level}  FILLER   PICTURE X({len(letters)}).")
        inward.append(f"           {level}  {label}I  PIC {given.get('PICIN', '').strip(chr(39)) or f'X({length})'}.")
        outward.append(f"           {level}  FILLER PICTURE X(3).")
        outward += [f"           {level}  {label}{x}    PICTURE X." for x in letters]
        outward.append(f"           {level}  {label}O  PIC {given.get('PICOUT', '').strip(chr(39)) or f'X({length})'}.")
    return (inward if mode in ("IN", "INOUT") else []) + (outward if mode in ("OUT", "INOUT") else [])


def find(name: str, folders: list[Path]) -> Path | None:
    """The BMS source of a mapset."""
    for folder in folders:
        for stem in (name, name.upper(), name.lower()):
            for suffix in (".bms", ".BMS"):
                if (folder / (stem + suffix)).is_file():
                    return folder / (stem + suffix)
    return None
