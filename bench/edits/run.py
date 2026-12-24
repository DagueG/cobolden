"""How many edits does ``cobolden diff`` tell apart?

    python bench/edits/run.py SET WORK --carddemo DIR [--cbsa DIR] [--seconds N] [--jobs N] [ID...]

SET is ``first`` (60 edits) or ``second`` (40). Both were written, each edit
with an input that shows it, by an AI agent that knew nothing of how this tool
works. ``*_first_run.json`` is the result before anyone looked at the edits,
``*_now.json`` the one after the misses served to improve the tool. Writes
WORK/results.json and one report for each edit.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from cobolden.diff import diff
from cobolden.difftext import text, to_json
from cobolden.suite import Project

HERE = Path(__file__).parent


def one(which: str, roots: dict[str, str], name: str, work: str, seconds: float) -> dict:
    started = time.time()
    meta = json.loads((HERE / which / f"{name}.json").read_text())
    root = Path(roots[meta.get("application", "carddemo")])
    out: dict = {"id": name, "program": meta["program"], "equivalent": meta["equivalent"], "what": meta["what"], "difficulty": meta["difficulty"]}
    copy = sorted({p.parent for p in root.rglob("*") if p.suffix.lower() in (".cpy", ".dcl", ".bms")})
    try:
        with tempfile.TemporaryDirectory() as scratch:
            source = root / re.search(r"^--- a/(.*)$", (HERE / which / f"{name}.patch").read_text(encoding="latin-1"), re.MULTILINE)[1]
            edited = Path(scratch) / source.name
            edited.write_bytes(source.read_bytes())
            subprocess.run(["patch", "-s", str(edited), str(HERE / which / f"{name}.patch")], check=True)
            old, new = (Project(x, copy, [source.parent]).load() for x in (source, edited))
            result = diff(old, new, Path(scratch) / "work", seconds)
        (Path(work) / f"{name}.txt").write_text(text(result))
        (Path(work) / f"{name}.json").write_text(json.dumps(to_json(result), indent=1))
        out |= {"status": result.status, "confirmed": sum(f.confirmed for f in result.findings), "extreme": all(f.cut for f in result.findings),
                "inputs": result.inputs, "differences": [f.texts for f in result.findings], "open": [x for u in result.units for x in u.open]}
    except Exception:
        out |= {"status": "crash", "detail": "".join(traceback.format_exc().splitlines(True)[-6:])}
    out["seconds"] = round(time.time() - started, 1)
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("set", choices=("first", "second")), p.add_argument("work"), p.add_argument("ids", nargs="*")
    p.add_argument("--seconds", type=float, default=60), p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--carddemo", required=True), p.add_argument("--cbsa", default=".")
    a = p.parse_args()
    Path(a.work).mkdir(parents=True, exist_ok=True)
    names = [x.stem for x in sorted((HERE / a.set).glob("*.json")) if not a.ids or x.stem in a.ids]
    rows = []
    with ProcessPoolExecutor(a.jobs) as pool:
        jobs = [pool.submit(one, a.set, {"carddemo": a.carddemo, "cbsa": a.cbsa}, x, a.work, a.seconds) for x in names]
        for job in as_completed(jobs):
            r = job.result()
            rows.append(r)
            print(f"{r['id']} {r['program']:9} {r['status']:9} {r.get('confirmed', ''):>2} {'extreme' if r.get('confirmed') and r['extreme'] else '':7} "
                  f"{r['seconds']:6.1f} s  {'= ' if r['equivalent'] else ''}{r['what'][:90]}", flush=True)
            if r["status"] == "crash":
                print(r["detail"])
    rows.sort(key=lambda r: r["id"])
    (Path(a.work) / "results.json").write_text(json.dumps(rows, indent=1))
    real, same = [r for r in rows if not r["equivalent"]], [r for r in rows if r["equivalent"]]
    print(f"{sum(r['status'] == 'differs' and r['confirmed'] > 0 for r in real)} of {len(real)} changes shown by an input and confirmed in GnuCOBOL, "
          f"{sum(r['status'] == 'differs' for r in real)} shown in all")
    print(f"{sum(r['status'] == 'differs' for r in same)} of {len(same)} equivalent edits said to differ")


if __name__ == "__main__":
    main()
