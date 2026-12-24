"""Generate tests for every CardDemo program and replay them under GnuCOBOL.

    python bench/carddemo/run.py CARDDEMO_DIR WORK_DIR [--seconds N] [PROGRAM...]

Writes WORK_DIR/results.json. Line coverage is read from GnuCOBOL's own
traces; a case counts only when both sides give the same result.
"""
from __future__ import annotations

import argparse, json, sys, traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from cobolden.explorer import Explorer
from cobolden.layout import IBM
from cobolden.parser import ParseError, parse_file
from cobolden.runner import BuildError, Runner, compare
from cobolden.source import SourceError

CALLED = {"CSUTLDTC", "CBSTM03B"}


def one(root: str, work: str, path: str, seconds: float) -> dict:
    source, app = Path(path), Path(root) / "app"
    out: dict = {"program": source.stem, "status": "ok"}
    folders = [p for p in app.rglob("*") if p.is_dir() and (p.name.lower().startswith("cpy") or p.name == "dcl")]
    try:
        programs, sources = parse_file(source, folders, "fixed"), [source]
        ex = Explorer(programs, seconds=seconds)
        needed = {getattr(s.a["program"], "value", "").strip() for s in ex.statements.values() if s.verb == "CALL"} & CALLED - {source.stem}
        main_statements = list(ex.statements.values())
        for name in sorted(needed):
            extra = next(p for p in (app / "cbl").iterdir() if p.stem == name)
            sources.append(extra)
            programs += parse_file(extra, folders, "fixed")
        if needed:
            ex = Explorer(programs, seconds=seconds)
        report = ex.explore()
        own = {i for i, s in ex.statements.items() if s in main_statements}
        branches = {b for b in report.all_branches if b[0] in own}
        out |= {"seconds": round(report.seconds, 1), "runs": report.runs, "cases": len(report.kept),
                "branches": len(branches), "branches_hit": len(branches & report.branches),
                "missing": sorted((ex.statements[i].line, ex.statements[i].verb, str(w)) for i, w in branches - report.branches),
                "findings": sorted({(k[0], ex.statements[k[1]].line, text) for k, (text, _) in report.findings.items()})}
        stubs = {c[0] for _, r in report.kept for c in r.calls} | {
            getattr(s.a["program"], "value", "").strip() for s in ex.statements.values() if s.verb == "CALL"} - {p.name for p in programs} - {""}
        runner = Runner(sources, programs, Path(work) / source.stem, folders, IBM, ex.shapes, stubs, statements=main_statements)
        runner.build()
        seen, same, different = set(), 0, []
        for case, result in report.kept:
            outcome = runner.run(case, execs=result.execs)
            problems = compare(result, outcome, case.files)
            same += not problems
            if not problems:
                seen |= {line for name, line in outcome.lines if name == programs[0].name}
            else:
                different.append([case.name, case.reason, problems])
        lines = runner.universe(source, programs[0].name)
        out |= {"lines": len(lines), "lines_hit": len(lines & seen), "same": same, "different": different}
    except (ParseError, SourceError) as x:
        out |= {"status": "refused", "detail": str(x).replace(root, "")}
    except BuildError as x:
        out |= {"status": "cobc", "detail": str(x).replace(root, "")[:400]}
    except Exception:
        out |= {"status": "crash", "detail": "".join(traceback.format_exc().splitlines(True)[-6:])}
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
        for job in as_completed([pool.submit(one, a.root, a.work, str(f), a.seconds) for f in files]):
            r = job.result()
            done[r["program"]] = r
            target.write_text(json.dumps(sorted(done.values(), key=lambda r: r["program"]), indent=1))
            if r["status"] != "ok":
                print(f"{r['program']:9} {r['status']}: {r['detail'][-300:]}", flush=True)
                continue
            print(f"{r['program']:9} {r['seconds']:5.0f}s  lines {r['lines_hit']}/{r['lines']} {100 * r['lines_hit'] / r['lines']:5.1f}%  "
                  f"branches {r['branches_hit']}/{r['branches']}  same {r['same']}/{r['cases']}  findings {len(r['findings'])}", flush=True)
    ok = [r for r in done.values() if r["status"] == "ok"]
    total = {k: sum(r[k] for r in ok) for k in ("lines", "lines_hit", "branches", "branches_hit", "cases", "same")}
    print(f"{len(ok)} programs: lines {total['lines_hit']}/{total['lines']} {100 * total['lines_hit'] / max(1, total['lines']):.1f}%  "
          f"branches {total['branches_hit']}/{total['branches']} {100 * total['branches_hit'] / max(1, total['branches']):.1f}%  same {total['same']}/{total['cases']}")


if __name__ == "__main__":
    main()
