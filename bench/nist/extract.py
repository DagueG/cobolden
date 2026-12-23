"""Extract the programs of the NIST COBOL-85 validation suite (newcob.val).

    python bench/nist/extract.py newcob.val OUTDIR

This does what the suite's own EXEC85 program does: it picks the optional
source lines (a letter in column 7) and replaces the ``XXXXXnnn`` cards that
stand for implementor names. The mapping below is the only local decision.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

# Optional lines kept as code. The rest become comments. These are the defaults
# of EXEC85 (paragraph B10-1-INIT-OPTION-SWITCHES).
KEEP = set("AEHLTY")
# D is a real COBOL indicator (debugging line) in these programs only.
DEBUG_PROGRAMS = {"DB101A", "DB102A", "DB103M", "SM101A", "KP008"}

CARDS = {
    "051": "SWITCH-1", "052": "SWITCH-2",
    "053": "", "054": "",
    "055": '"REPORT"', "056": "SYSOUT", "057": "SYSIN",
    "058": '"POPFILE"', "062": '"RAWDATA"',
    "063": '" $()*+,-./0123456789;<=>ABCDEFGHIJKLMNOPQRSTUVWXYZ"',
    "065": "1000", "067": "65536", "070": "STANDARD-1", "073": "SYSOUT", "074": "FILE-ID",
    "081": '"@[]{}|~!"', "082": "HOST", "083": "HOST", "084": "OMITTED",
    "068": "12", "090": "66", "091": "69",  # ordinals of A and D in ASCII
}


def cards(line: str) -> str:
    def value(match: re.Match[str]) -> str:
        number = match.group(2)
        return CARDS.get(number, f'"XXXXX{number}"' if match.group(1) == "X" else f'"XXXXP{number}"')

    return re.sub(r"\bXXXX([XPD])(\d{3})\b", value, line)


def main(source: str, target: str) -> None:
    out = Path(target)
    (out / "copy").mkdir(parents=True, exist_ok=True)
    index = []
    name = kind = ""
    body: list[str] = []
    for line in Path(source).read_text(encoding="latin-1").split("\n"):
        if line.startswith("*HEADER"):
            parts = [p.strip() for p in line[1:60].split(",")]
            kind, name, body = parts[1], parts[2], []
            called = name if len(parts) > 4 and parts[4] else ""  # the main program
            name = parts[4] if called else name
            continue
        if line.startswith("*END-OF") and name:
            if kind == "DATA*":
                (out / f"{name}.dat").write_text("\n".join(x.rstrip() for x in body) + "\n", encoding="latin-1")
            elif name != "EXEC85":
                rows = []
                for row in body:
                    mark = row[6:7]
                    if mark.isalpha() and not (mark == "D" and name in DEBUG_PROGRAMS):
                        row = row[:6] + (" " if mark in KEEP else "*") + row[7:]
                    rows.append(cards(row[:72]).rstrip())
                folder, suffix = (out / "copy", "") if kind == "CLBRY" else (out, ".cbl")
                (folder / (name + suffix)).write_text("\n".join(rows) + "\n", encoding="latin-1")
                if kind == "COBOL":
                    index.append({"name": name, "module": name[:2], "main": called or name})
            name = ""
            continue
        if name:
            body.append(line)
    (out / "index.json").write_text(json.dumps(index, indent=1))
    print(f"{len(index)} programs, {len(list((out / 'copy').iterdir()))} library members")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
