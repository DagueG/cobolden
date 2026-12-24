"""Run the NIST programs on our machine and compare with GnuCOBOL's reports."""
from __future__ import annotations

import collections
import json
import re
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from run_cobc import SUMMARY

from cobolden.files import Disk
from cobolden.layout import LayoutError
from cobolden.machine import Fault, Machine, NotModelled, StepLimit
from cobolden.parser import ParseError, Unsupported, parse_file
from cobolden.source import SourceError


def summary(lines: list[bytes]) -> dict[str, int] | None:
    text = b"\n".join(lines).decode("latin-1")
    got = {}
    for key, pattern in SUMMARY.items():
        m = re.search(pattern, text)
        if m:
            got[key] = 0 if m.group(1) == "NO" else int(m.group(1))
    return got if "passed" in got or "failed" in got else None


def main(root: str, only: list[str]) -> None:
    base = Path(root)
    index = json.loads((base / "index.json").read_text())
    subs = collections.defaultdict(list)
    for e in index:
        if e["main"] != e["name"]:
            subs[e["main"]].append(e["name"])
    sub_names = {x for v in subs.values() for x in v}
    reference = json.loads((base / "cobc.json").read_text())
    disks: dict[str, Disk] = collections.defaultdict(Disk)
    results, started = {}, time.time()
    everything = {}

    def parse(name):
        if name not in everything:
            everything[name] = parse_file(base / f"{name}.cbl", [base / "copy"], "fixed")
        return everything[name]

    for e in index:
        n = e["name"]
        if n in sub_names or (only and not any(n.startswith(o) for o in only)):
            continue
        disk = disks[n[:2]]
        disk.files.pop("REPORT", None)
        m = None
        try:
            programs = list(parse(n))
            for other in index:
                if other["name"] in sub_names and other["name"][:2] == n[:2] and other["name"] != n:
                    try:
                        programs += parse(other["name"])
                    except (ParseError, SourceError):
                        pass
            data = base / f"{n}.dat"
            m = Machine(programs, disk=disk, stdin=data.read_bytes().split(b"\n") if data.exists() else [], max_steps=3_000_000)
            m.switches[1] = True
            m.run(programs[0].name)
            status = "ran"
            detail = ""
        except (Unsupported, NotModelled) as x:
            status, detail = "unsupported", str(x)
        except (ParseError, SourceError, LayoutError) as x:
            status, detail = "parse", str(x)
        except Fault as x:
            status, detail = "fault", str(x)
        except StepLimit as x:
            status, detail = "loop", str(x)
        except Exception as x:
            status = "crash"
            detail = "".join(traceback.format_exc().splitlines(True)[-5:]) if only else f"{type(x).__name__}: {x} @ {m.stmt.line if m and m.stmt else '?'}"
        report = disk.files.get("REPORT")
        got = summary(report.text) if report else None
        if report:
            (base / "reports").mkdir(exist_ok=True)
            (base / "reports" / f"{n}.ours").write_bytes(b"\n".join(report.text) + b"\n")
        results[n] = {"status": status, "detail": detail.replace(str(base) + "/", ""), **(got or {})}
    (base / "ours.json").write_text(json.dumps(results, indent=1))
    table = collections.defaultdict(collections.Counter)
    for n, r in results.items():
        c, t = reference.get(n, {}), table[n[:2]]
        t["programs"] += 1
        t["same"] += r["status"] == "ran" and all(r.get(k, 0) == c.get(k, 0) for k in SUMMARY)
        for k in ("passed", "failed"):
            t[k] += r.get(k, 0)
        t["cobc-passed"] += c.get("passed", 0)
        t[r["status"]] += 1
    keys = ("programs", "same", "passed", "failed", "cobc-passed", "ran", "unsupported", "parse", "fault", "loop", "crash")
    print("mod  " + " ".join(f"{k:>11}" for k in keys))
    for mod, t in sorted(table.items()):
        print(f"{mod:4} " + " ".join(f"{t[k]:11}" for k in keys))
    print("all  " + " ".join(f"{sum(t[k] for t in table.values()):11}" for k in keys), f"  {time.time() - started:.0f}s")
    for n, r in results.items():
        c = reference.get(n, {})
        if r["status"] != "ran" or any(r.get(k, 0) != c.get(k, 0) for k in SUMMARY):
            print(f"{n} {r['status']} ours {r.get('passed')}/{r.get('failed')} cobc {c.get('passed')}/{c.get('failed')} {r['detail'][:600 if only else 130]}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
