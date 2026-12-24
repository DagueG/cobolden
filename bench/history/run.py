"""What did real changes to public COBOL programs change?

    python bench/history/run.py CLONES WORK [--seconds N] [--jobs N] [REPOSITORY...]

CLONES holds full clones of the repositories below. Every commit that touched
a COBOL program is compared with its parent. Writes WORK/results.json; pairs
already done are kept.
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
from cobolden.diff import NotComparable, diff
from cobolden.difftext import text, to_json
from cobolden.layout import LayoutError
from cobolden.machine import Fault, NotModelled
from cobolden.runner import BuildError
from cobolden.source import SourceError, lex, strip_format
from cobolden.suite import ParseError, Project

REPOSITORIES = ("aws-samples/aws-mainframe-modernization-carddemo", "cicsdev/cics-banking-sample-application-cbsa", "cicsdev/cics-genapp",
                "cicsdev/cics-async-api-credit-card-application-example", "cicsdev/cics-async-api-redbooks", "IBM/dbb-zappbuild",
                "IBM/zopeneditor-sample", "openmainframeproject/cobol-programming-course", "openmainframeproject/cobol-check", "walmartlabs/zFAM",
                "walmartlabs/zUID", "neopragma/cobol-samples", "shamrice/COBOL-Examples", "dscobol/Cobol-Projects", "debinix/openjensen")
SOURCES = re.compile(r"\.(cbl|cob|cobol|pco)$", re.IGNORECASE)
KEPT = (".cbl", ".cob", ".cobol", ".pco", ".cpy", ".copy", ".dcl", ".inc", ".bms", "")


def git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, check=False).stdout.decode("latin-1")


def words(raw: str) -> list | None:
    try:
        return [t.key() for t in lex(strip_format(raw, "x"))]
    except SourceError:
        return None


def pairs(clone: Path) -> list[dict]:
    """Commits that changed more than comments and layout, once each."""
    out, seen, commit = [], set(), ["", "", ""]
    for line in git(clone, "log", "--no-merges", "--diff-filter=M", "--name-only", "--format=@%H|%ad|%s", "--date=short").splitlines():
        if line.startswith("@"):
            commit = line[1:].split("|", 2)
        elif SOURCES.search(line):
            a, b = words(git(clone, "show", f"{commit[0]}~1:{line}")), words(git(clone, "show", f"{commit[0]}:{line}"))
            if a and b and a != b and (key := (Path(line).name, hash(tuple(a)), hash(tuple(b)))) not in seen:
                seen.add(key)
                out.append({"repository": clone.name, "commit": commit[0], "date": commit[1], "title": commit[2], "file": line})
    return out


def tree(clone: Path, ref: str, work: Path) -> Path:
    folder = work / "trees" / f"{clone.name}-{git(clone, 'rev-parse', ref).strip()[:12]}"
    if not (folder / ".done").exists():
        folder.mkdir(parents=True, exist_ok=True)
        archive = subprocess.Popen(["git", "-C", str(clone), "archive", ref], stdout=subprocess.PIPE)
        subprocess.run(["tar", "x", "--no-same-owner", "-C", str(folder)], stdin=archive.stdout, stderr=subprocess.DEVNULL, check=False)
        for f in folder.rglob("*"):
            if f.is_file() and f.suffix.lower() not in KEPT:
                f.unlink()
        (folder / ".done").touch()
    return folder


def one(clones: str, work: str, pair: dict, seconds: float) -> dict:
    clone, started, out = Path(clones) / pair["repository"], time.time(), dict(pair)
    try:
        a, b = tree(clone, pair["commit"] + "~1", Path(work)), tree(clone, pair["commit"], Path(work))
        old, new = (Project(x / pair["file"], sorted({f.parent for f in x.rglob("*") if f.is_file() and f.suffix.lower() in KEPT[:-1]}), []).load() for x in (a, b))
        with tempfile.TemporaryDirectory() as scratch:
            result = diff(old, new, Path(scratch), seconds)
        name = f"{pair['repository']}-{pair['commit'][:10]}-{Path(pair['file']).stem}"
        (Path(work) / f"{name}.txt").write_text(f"{pair['title']}\n\n{text(result)}\n")
        (Path(work) / f"{name}.json").write_text(json.dumps(to_json(result), indent=1))
        out |= {"status": result.status, "changes": len(result.changes), "findings": len(result.findings),
                "confirmed": sum(f.confirmed for f in result.findings), "extreme": sum(f.cut for f in result.findings), "report": name}
    except NotComparable as x:
        out |= {"status": "broken" if "cannot be run" in str(x) else "layout", "detail": str(x)}
    except (ParseError, SourceError, LayoutError, NotModelled) as x:
        out |= {"status": "refused", "detail": str(x).replace(work, "")[-160:]}
    except (BuildError, Fault) as x:
        out |= {"status": "refused", "detail": str(x).replace(work, "")[:200]}
    except Exception:
        out |= {"status": "crash", "detail": "".join(traceback.format_exc().splitlines(True)[-6:])}
    out["seconds"] = round(time.time() - started, 1)
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("clones"), p.add_argument("work"), p.add_argument("repositories", nargs="*")
    p.add_argument("--seconds", type=float, default=60), p.add_argument("--jobs", type=int, default=2)
    a = p.parse_args()
    clones, work = Path(a.clones).resolve(), Path(a.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    target = work / "results.json"
    rows = json.loads(target.read_text()) if target.exists() else []
    done = {(r["commit"], r["file"]) for r in rows}
    todo = [x for r in REPOSITORIES if (clones / r.split("/")[1]).is_dir() and (not a.repositories or r.split("/")[1] in a.repositories)
            for x in pairs(clones / r.split("/")[1]) if (x["commit"], x["file"]) not in done]
    print(f"{len(todo)} changes to look at", flush=True)
    for x in todo:  # one at a time: two jobs must not unpack the same tree
        for ref in ("~1", ""):
            tree(clones / x["repository"], x["commit"] + ref, work)
    with ProcessPoolExecutor(a.jobs, max_tasks_per_child=6) as pool:
        for job in as_completed([pool.submit(one, str(clones), str(work), x, a.seconds) for x in todo]):
            r = job.result()
            rows.append(r)
            print(f"{r['repository'][:14]:14} {r['commit'][:8]} {Path(r['file']).stem[:10]:10} {r['status']:9} {r.get('confirmed', ''):>2} {r['seconds']:6.1f} s  {r['title'][:70]}",
                  flush=True)
            if r["status"] in ("crash", "refused"):
                print("    " + r["detail"].strip().replace("\n", "\n    "), flush=True)
            target.write_text(json.dumps(rows, indent=1))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print(counts)


if __name__ == "__main__":
    main()
