"""Run the NIST programs under GnuCOBOL and record what each one reports."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SUMMARY = {
    "passed": r"(\d+)\s+OF\s*(\d+)\s+TESTS WERE",
    "failed": r"(\d+|NO)\s+TEST\(S\) FAILED",
    "deleted": r"(\d+|NO)\s+TEST\(S\) DELETED",
    "inspect": r"(\d+|NO)\s+TEST\(S\) REQUIRE",
}


def read_report(path: Path) -> dict[str, int] | None:
    if not path.exists():
        return None
    text = path.read_text(encoding="latin-1")
    got = {}
    for key, pattern in SUMMARY.items():
        m = re.search(pattern, text)
        if m:
            got[key] = 0 if m.group(1) == "NO" else int(m.group(1))
    return got if "passed" in got or "failed" in got else None


def main(root: str) -> None:
    base = Path(root).resolve()
    index = json.loads((base / "index.json").read_text())
    (base / "bin").mkdir(exist_ok=True)

    def build(entry):
        n = entry["name"]
        r = subprocess.run(["cobc", "-m", "-std=cobol85", "-frelax-syntax-checks", "-I", "copy", "-o", f"bin/{n}.so", f"{n}.cbl"],
                           cwd=base, capture_output=True, text=True)
        return n, r.returncode == 0, next((x for x in r.stderr.splitlines() if "error" in x), "")

    with ThreadPoolExecutor(2) as pool:
        built = {n: (ok, err) for n, ok, err in pool.map(build, index)}
    subs = {e["name"] for e in index if e["main"] != e["name"]}
    results = {}
    for entry in index:
        n = entry["name"]
        if n in subs:
            continue
        ok, err = built[n]
        if not ok:
            results[n] = {"status": "compile", "detail": err}
            continue
        run = base / "run" / entry["module"]
        run.mkdir(parents=True, exist_ok=True)
        (run / "REPORT").unlink(missing_ok=True)
        stdin = base / f"{n}.dat"
        env = {**os.environ, "COB_LIBRARY_PATH": str(base / "bin"), "COB_SWITCH_1": "ON", "COB_SWITCH_2": "OFF"}
        try:
            r = subprocess.run(["cobcrun", n], cwd=run, env=env, capture_output=True, timeout=20,
                               input=stdin.read_bytes() if stdin.exists() else b"")
            code = r.returncode
            detail = r.stderr.decode("latin-1")[:200]
        except subprocess.TimeoutExpired:
            code, detail = "timeout", ""
        got = read_report(run / "REPORT")
        if (run / "REPORT").exists():
            (base / "reports").mkdir(exist_ok=True)
            shutil.copy(run / "REPORT", base / "reports" / f"{n}.cobc")
        results[n] = {"status": "ran" if got else "no-report", "code": code, "detail": detail, **(got or {})}
    (base / "cobc.json").write_text(json.dumps(results, indent=1))
    total = {}
    for n, r in results.items():
        t = total.setdefault(n[:2], dict.fromkeys(("programs", "clean", "passed", "failed", "deleted", "inspect", "compile", "noreport"), 0))
        t["programs"] += 1
        t["compile"] += r["status"] == "compile"
        t["noreport"] += r["status"] == "no-report"
        t["clean"] += r["status"] == "ran" and not r.get("failed")
        for k in ("passed", "failed", "deleted", "inspect"):
            t[k] += r.get(k, 0)
    print("mod  " + " ".join(f"{k:>9}" for k in next(iter(total.values()))))
    for m, t in sorted(total.items()):
        print(f"{m:4} " + " ".join(f"{v:9}" for v in t.values()))
    print("all  " + " ".join(f"{sum(t[k] for t in total.values()):9}" for k in next(iter(total.values()))))


if __name__ == "__main__":
    main(sys.argv[1])
