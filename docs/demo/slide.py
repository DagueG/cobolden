"""One input, one field that moves: what both versions do at each value.

    python docs/demo/slide.py CARDDEMO OUTPUT.json

The results come from GnuCOBOL. The page only shows what is recorded here.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from cobolden import values as V
from cobolden.cases import Case, FileInput
from cobolden.suite import Project, number_text, picture


def edited(carddemo: Path, edit: str, folder: Path) -> Path:
    meta = json.loads((ROOT / "bench" / "edits" / "first" / f"{edit}.json").read_text())
    source = next(p for p in (carddemo / "app" / "cbl").iterdir() if p.stem == meta["program"])
    target = folder / source.name
    target.write_bytes(source.read_bytes())
    subprocess.run(["patch", "-s", str(target), str(ROOT / "bench" / "edits" / "first" / f"{edit}.patch")], check=True)
    return target


def record(shape: object, given: dict[str, object]) -> bytes:
    data = bytearray(b" " * shape.high)
    for offset, size, t, name in shape.fields:
        value = given.get(name, 0 if t.kind == 0 or picture(t) else "")
        data[offset : offset + size] = V.write_number((round(value * 10 ** max(t.scale, 0)), max(t.scale, 0)), size, t) if picture(t) else str(value).encode().ljust(size)
    return bytes(data)


def main() -> None:
    carddemo, target = Path(sys.argv[1]), Path(sys.argv[2])
    copy = [carddemo / "app" / "cpy"]
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch)
        (folder / "new").mkdir()
        old = Project(carddemo / "app" / "cbl" / "CBTRN02C.cbl", copy, []).load()
        new = Project(edited(carddemo, "01", folder / "new"), copy, []).load()
        shapes = old.explorer(seconds=0).shapes
        card = "4000001234567899"
        fixed = {
            "XREFFILE": {"XREF-CARD-NUM": card, "XREF-CUST-ID": 17, "XREF-ACCT-ID": 17},
            "ACCTFILE": {"ACCT-ID": 17, "ACCT-ACTIVE-STATUS": "Y", "ACCT-CURR-BAL": 480, "ACCT-CREDIT-LIMIT": 500, "ACCT-CASH-CREDIT-LIMIT": 100,
                         "ACCT-OPEN-DATE": "2021-03-02", "ACCT-EXPIRAION-DATE": "2028-03-31", "ACCT-REISSUE-DATE": "2025-03-31",
                         "ACCT-CURR-CYC-CREDIT": 480, "ACCT-CURR-CYC-DEBIT": 0, "ACCT-ADDR-ZIP": "10001", "ACCT-GROUP-ID": "STANDARD"},
            "TCATBALF": {"TRANCAT-ACCT-ID": 17, "TRANCAT-TYPE-CD": "01", "TRANCAT-CD": 1, "TRAN-CAT-BAL": 480},
        }
        runners = []
        for tag, project in (("a", old), ("b", new)):
            runner = project.runner(folder / tag, shapes, set())
            runner.build()
            runners.append(runner)
        rows = []
        for amount in range(1, 81):
            case = Case()
            sale = {"DALYTRAN-ID": "0000000000000001", "DALYTRAN-TYPE-CD": "01", "DALYTRAN-CAT-CD": 1, "DALYTRAN-SOURCE": "POS TERM",
                    "DALYTRAN-DESC": "Corner bakery", "DALYTRAN-AMT": amount, "DALYTRAN-MERCHANT-ID": 800000000, "DALYTRAN-MERCHANT-NAME": "Corner bakery",
                    "DALYTRAN-MERCHANT-CITY": "Albany", "DALYTRAN-MERCHANT-ZIP": "12207", "DALYTRAN-CARD-NUM": card,
                    "DALYTRAN-ORIG-TS": "2026-12-24 08:10:00.000000"}
            for name, given in {"DALYTRAN": sale, **fixed}.items():
                s = shapes[name]
                case.files[name] = FileInput(s.entry.organization, [record(s, given)], s.keys, s.duplicates, s.low, s.high)
            both = []
            for runner in runners:
                out = runner.run(case)
                fields = {n: (o, z, t) for o, z, t, n in shapes["ACCTFILE"].fields}
                o, z, t = fields["ACCT-CURR-BAL"]
                rejected = out.files["DALYREJS"] or []
                both.append({"accepted": len(out.files["TRANFILE"] or []) == 1, "balance": number_text(out.files["ACCTFILE"][0][o : o + z], picture(t)),
                             "reason": rejected[0][350:].decode("latin-1").strip() if rejected else "", "code": out.code})
            rows.append({"amount": amount, "before": both[0], "after": both[1]})
    target.write_text(json.dumps(rows, indent=1) + "\n")
    for r in rows[::7]:
        print(r)


main()
