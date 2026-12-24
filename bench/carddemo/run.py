"""Generate tests for every program of AWS CardDemo, as ``cobolden generate`` does.

    git clone https://github.com/aws-samples/aws-mainframe-modernization-carddemo
    python bench/carddemo/run.py CARDDEMO_DIR WORK_DIR [--seconds N] [--jobs N] [PROGRAM...]

Writes WORK_DIR/results.json and one suite and one report for each program.
Line coverage is read from GnuCOBOL's own traces; a case counts only when our
machine and GnuCOBOL give the same result.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from cobolden.machine import NotModelled
from cobolden.report import write_report
from cobolden.runner import BuildError
from cobolden.source import SourceError
from cobolden.suite import ParseError, Project, generate, save


def one(root: str, work: str, path: str, seconds: float) -> dict:
    source, app, started = Path(path), Path(root) / "app", time.time()
    out: dict = {"program": source.stem, "folder": source.parent.parent.name, "status": "ok"}
    folders = [p for p in app.rglob("*") if p.is_dir() and (p.name.lower().startswith("cpy") or p.name == "dcl")]
    try:
        project = Project(source, folders, [app / "cbl"]).load()
        suite = generate(project, Path(work) / "build" / source.stem, seconds)
        save(suite, Path(work) / f"{source.stem}.tests.json")
        write_report(suite, project, Path(work) / f"{source.stem}.tests.html")
        c, m = suite["coverage"], suite["mutants"]
        out |= {k: c[k] for k in ("lines", "lines_hit", "branches", "branches_hit", "missing", "missed_lines")}
        out |= {"online": "COMMAREA" in suite["layouts"], "cases": len(suite["cases"]) + len(suite["disagreements"]),
                "same": len(suite["cases"]), "different": suite["disagreements"], "mutants": m["total"], "possible": m["possible"], "tried": m["tried"], "caught": m["caught"],
                "findings": suite["findings"], "stubs": suite["stubs"]}
    except (ParseError, SourceError, NotModelled) as x:
        out |= {"status": "refused", "detail": str(x).replace(root, "")}
    except BuildError as x:
        out |= {"status": "cobc", "detail": str(x).replace(root, "")[:400]}
    except Exception:
        out |= {"status": "crash", "detail": "".join(traceback.format_exc().splitlines(True)[-6:])}
    out["seconds"] = round(time.time() - started, 1)
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("root"), p.add_argument("work"), p.add_argument("programs", nargs="*")
    p.add_argument("--seconds", type=float, default=60), p.add_argument("--jobs", type=int, default=2)
    a = p.parse_args()
    files = sorted((x for x in (Path(a.root) / "app").rglob("*") if x.suffix.lower() == ".cbl"), key=lambda x: -x.stat().st_size)
    files = [x for x in files if not a.programs or x.stem in a.programs]
    Path(a.work).mkdir(parents=True, exist_ok=True)
    target = Path(a.work) / "results.json"
    done = {r["program"]: r for r in json.loads(target.read_text())} if target.exists() else {}
    with ProcessPoolExecutor(a.jobs, max_tasks_per_child=1) as pool:
        jobs = {pool.submit(one, a.root, a.work, str(f), a.seconds): f for f in files}
        for job in as_completed(jobs):
            try:
                r = job.result()
            except BrokenProcessPool:
                r = {"program": jobs[job].stem, "status": "killed", "detail": "out of memory?"}
            done[r["program"]] = r
            target.write_text(json.dumps(sorted(done.values(), key=lambda r: r["program"]), indent=1))
            if r["status"] != "ok":
                print(f"{r['program']:9} {r['status']}: {r['detail'][-300:]}", flush=True)
                continue
            print(f"{r['program']:9} {r['seconds']:5.0f}s  lines {r['lines_hit']}/{r['lines']} {100 * r['lines_hit'] / r['lines']:5.1f}%  "
                  f"branches {r['branches_hit']}/{r['branches']}  same {r['same']}/{r['cases']}  "
                  f"mistakes {r['caught']}/{r['mutants']}  findings {len(r['findings'])}", flush=True)
    for title, rows in (("batch", [r for r in done.values() if r["status"] == "ok" and not r["online"]]),
                        ("online", [r for r in done.values() if r["status"] == "ok" and r["online"]])):
        t = {k: sum(r[k] for r in rows) for k in ("lines", "lines_hit", "branches", "branches_hit", "cases", "same", "mutants", "caught")}
        if rows:
            print(f"{len(rows)} {title} programs: lines {t['lines_hit']}/{t['lines']} {100 * t['lines_hit'] / t['lines']:.1f}%  "
                  f"branches {t['branches_hit']}/{t['branches']} {100 * t['branches_hit'] / t['branches']:.1f}%  same {t['same']}/{t['cases']}  "
                  f"mistakes {t['caught']}/{t['mutants']} {100 * t['caught'] / t['mutants']:.1f}%")


if __name__ == "__main__":
    main()
