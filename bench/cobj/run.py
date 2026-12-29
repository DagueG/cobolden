"""Translate CardDemo to Java with Hagane COBOL or opensource COBOL 4J and run cobolden's tests on it.

    python bench/carddemo/run.py CARDDEMO_DIR WORK_DIR --seconds 120
    python bench/cobj/run.py CARDDEMO_DIR WORK_DIR [PROGRAM...]

Needs ``cobj`` on the PATH. Programs with EXEC statements are left out: their
answers from CICS or the database cannot be given to a translation.
Writes WORK_DIR/cobj.json.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from cobolden.cobj import Translated
from cobolden.migration import runnable, verify
from cobolden.suite import Project, load


def main() -> None:
    root, work, *wanted = sys.argv[1:]
    app, rows = Path(root) / "app", []
    for source in sorted((app / "cbl").iterdir()):
        suite = Path(work) / f"{source.stem}.tests.json"
        if source.suffix.lower() != ".cbl" or not suite.exists() or (wanted and source.stem not in wanted):
            continue
        tests = load(suite)
        if not any(runnable(x) for x in tests["cases"]) or any(x.get("execs") for x in tests["cases"]):
            continue
        with tempfile.TemporaryDirectory() as folder:
            java = Translated(Project(source, [app / "cpy"], [app / "cbl"]).load(), tests, Path(folder))
            failures, skipped, ran = verify(tests, [], Path(folder), 60, java)
        rows.append({"program": source.stem, "ran": ran, "skipped": skipped, "differ": {f.case: f.differences for f in failures}})
        print(f"{source.stem:10} {ran - len(failures)}/{ran} the same, {skipped} skipped", flush=True)
        for f in failures:
            print(f"    {f.case}: {f.differences[0][:150]}")
    print(f"{len(rows)} programs, {sum(r['ran'] for r in rows)} tests, {sum(len(r['differ']) for r in rows)} differ in {sum(bool(r['differ']) for r in rows)} programs")
    (Path(work) / "cobj.json").write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()
