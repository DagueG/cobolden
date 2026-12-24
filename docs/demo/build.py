"""Puts recorded results into the page.

    python docs/demo/build.py FIRST_WORK SECOND_WORK

FIRST_WORK and SECOND_WORK are what bench/edits/run.py wrote for each set.
The table of real commits comes from real.json. Writes docs/index.html.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EDITS = HERE.parents[1] / "bench" / "edits"
PICKS = (
    ("12", "A total is no longer reset", "On the report, the total of the second account includes the first one's."),
    ("37", "Upper case dropped from a password", "A user who types the password in lower case is now refused."),
    ("45", "A subtraction becomes MOVE ZEROS", "A balance too large for one payment is wiped out. Before, the rest was still due."),
    ("51", "A flag no longer set", "A change of user type is no longer saved."),
    ("15", "A formula split in two steps", "The interest charged is not the same amount any more."),
    ("13", "Four additions become one", "The report stays the same, and the tool finds no difference."),
)


def count(rows: list[dict]) -> dict[str, int]:
    real, same = [r for r in rows if not r["equivalent"]], [r for r in rows if r["equivalent"]]
    return {"real": len(real), "same": len(same), "shown": sum(r["status"] == "differs" for r in real), "alarms": sum(r["status"] == "differs" for r in same)}


def kind(r: dict) -> tuple[str, str]:
    if r["equivalent"]:
        return {"differs": ("miss", "false alarm"), "unsettled": ("open", "changes nothing, not settled")}.get(r["status"], ("same", "changes nothing, no difference reported"))
    return ("", "shown") if r["status"] == "differs" else ("miss", "missed")


def main() -> None:
    sets = []
    for name, work in zip(("first", "second"), sys.argv[1:3]):
        rows = json.loads((Path(work) / "results.json").read_text())
        begin = json.loads((EDITS / f"{name}_first_run.json").read_text())
        reports = {r["id"]: json.loads((Path(work) / f"{r['id']}.json").read_text()) for r in rows}
        for r in reports.values():  # the page has no use for the bytes
            for c in r["changes"]:
                for k in ("input", "before", "after", "alone", "unchecked", "extreme"):
                    c.pop(k, None)
        sets.append({"now": count(rows), "then": count(begin), "reports": reports, "rows": [
            {"id": r["id"], "program": r["program"], "what": r["what"], "report": reports[r["id"]], "kind": kind(r)[0], "label": kind(r)[1]} for r in rows]})
    reports = sets[0]["reports"]
    meta = {i: json.loads((EDITS / "first" / f"{i}.json").read_text()) for i, *_ in PICKS}
    real = json.loads((HERE / "real.json").read_text())
    data = {
        "slide": json.loads((HERE / "slide.json").read_text()),
        "hero": {"code": reports["01"]["changes"][0]["code"], "proof": (HERE / "proof.txt").read_text().strip()},
        "picks": [{"title": title, "program": f"{meta[i]['program']}, edit {i}", "what": meta[i]["what"], "plain": plain, "report": reports[i]} for i, title, plain in PICKS],
        "edits": {"open": [1, "25"], "sets": [{k: x[k] for k in ("now", "then", "rows")} for x in sets]},
        "real": real, "when": real["when"],
    }
    page = (HERE / "template.html").read_text().replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    (HERE.parent / "index.html").write_text(page)
    print(len(page) // 1024, "KB")


main()
