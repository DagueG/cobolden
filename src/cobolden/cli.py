"""Command line."""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

from .layout import LayoutError
from .machine import Fault, NotModelled
from .runner import BuildError
from .source import SourceError
from .suite import ParseError, Project, check, generate, load, save


def _project(a: argparse.Namespace, dialect: str | None = None) -> Project:
    return Project(Path(a.program), [Path(x) for x in a.copy], [Path(x) for x in a.library], dialect or a.dialect, a.format).load()


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("program", help="COBOL source")
    p.add_argument("-I", "--copy", action="append", default=[], metavar="DIR", help="copybook folder (repeat for several)")
    p.add_argument("-L", "--library", action="append", default=[], metavar="DIR", help="folder of the programs it calls")
    p.add_argument("--dialect", choices=("ibm", "gnu"), default="ibm")
    p.add_argument("--format", choices=("auto", "fixed", "free"), default="auto")


def _generate(a: argparse.Namespace, work: Path) -> int:
    from .report import write_report

    project = _project(a)
    say = (lambda text: print(text, file=sys.stderr, flush=True)) if a.verbose else (lambda text: None)
    suite = generate(project, work, a.seconds, not a.quick, say)
    target = Path(a.output or f"{project.source.stem}.tests.json")
    save(suite, target)
    page = target.with_suffix(".html")
    write_report(suite, project, page)
    c, m = suite["coverage"], suite["mutants"]
    print(f"{suite['program']}: {len(suite['cases'])} tests")
    print(f"  lines     {c['lines_hit']}/{c['lines']}  ({100 * c['lines_hit'] / max(1, c['lines']):.1f} %, from GnuCOBOL's trace)")
    print(f"  branches  {c['branches_hit']}/{c['branches']}  ({100 * c['branches_hit'] / max(1, c['branches']):.1f} %)")
    if m and m["total"]:
        print(f"  mistakes  {m['caught']}/{m['total']} small changes to the program make a test fail  ({100 * m['caught'] / m['total']:.0f} %)"
              + (f", from a sample of {m['tried']} out of {m['possible']}" if m["tried"] < m["possible"] else ""))
    for f in suite["findings"]:
        if f["kind"] != "data":
            print(f"  look at line {f['line']}: {f['text']}")
    doubtful = sorted({f["line"] for f in suite["findings"] if f["kind"] == "data"})
    if doubtful:
        print(f"  a field used as a number may hold none on line{'s' if len(doubtful) > 1 else ''} {', '.join(map(str, doubtful))}")
    if suite["stubs"]:
        print(f"  not provided, so simulated: {', '.join(suite['stubs'])}")
    if suite["disagreements"]:
        print(f"  {len(suite['disagreements'])} cases left out: our machine and GnuCOBOL disagree on them")
    print(f"  written to {target} and {page}")
    return 0


def _check(a: argparse.Namespace, work: Path) -> int:
    suite = load(Path(a.tests))
    project = _project(a, suite["dialect"])
    failures = check(project, suite, work)
    for f in failures:
        print(f"{f.case} differs ({f.reason or 'first run'})")
        for text in f.differences:
            print(f"    {text}")
    total = len(suite["cases"])
    print(f"{total - len(failures)} of {total} tests give the recorded result")
    return 1 if failures else 0


def _verify(a: argparse.Namespace, work: Path) -> int:
    from .migration import verify

    suite = load(Path(a.tests))
    failures, skipped, ran = verify(suite, a.command, work, a.timeout)
    for f in failures[: a.show]:
        print(f"{f.case} differs ({f.reason or 'first run'})")
        for text in f.differences:
            print(f"    {text}")
    if len(failures) > a.show:
        print(f"... and {len(failures) - a.show} more")
    print(f"{ran - len(failures)} of {ran} tests give the COBOL result" + (f"; {skipped} need a system failure and were skipped" if skipped else ""))
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cobolden", description="Generates regression tests for COBOL programs.")
    sub = p.add_subparsers(dest="action", required=True)
    g = sub.add_parser("generate", help="find inputs that take every branch and record what the program does")
    _common(g)
    g.add_argument("-o", "--output", metavar="FILE", help="suite to write (default: PROGRAM.tests.json)")
    g.add_argument("--seconds", type=float, default=60, help="search time (default: 60)")
    g.add_argument("--quick", action="store_true", help="branches only, skip the search for small mistakes")
    g.add_argument("-v", "--verbose", action="store_true")
    g.set_defaults(run=_generate)
    c = sub.add_parser("check", help="run the program again and compare with a suite")
    _common(c)
    c.add_argument("tests", help="suite made by generate")
    c.set_defaults(run=_check)
    v = sub.add_parser("verify", help="run a translation, in any language, on the suite of the original")
    v.add_argument("tests")
    v.add_argument("command", nargs="+", help="command that runs the translation")
    v.add_argument("--timeout", type=float, default=20)
    v.add_argument("--show", type=int, default=5, metavar="N", help="failures to detail (default: 5)")
    v.set_defaults(run=_verify)
    s = sub.add_parser("mcp", help="serve these commands to an AI agent (Model Context Protocol)")
    s.set_defaults(run=lambda a, work: __import__("cobolden.mcp_server", fromlist=["serve"]).serve())
    a = p.parse_args(argv)
    missing = [x for x in ("cobc", "gcc") if a.action in ("generate", "check") and shutil.which(x) is None]
    if missing:
        print(f"cobolden: {' and '.join(missing)} not found; install GnuCOBOL 3 and a C compiler", file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="cobolden-") as folder:
            return a.run(a, Path(folder))
    except (ParseError, SourceError, LayoutError) as x:
        print(f"cobolden: {x}", file=sys.stderr)
    except NotModelled as x:
        print(f"cobolden: {x} is not supported", file=sys.stderr)
    except BuildError as x:
        print(f"cobolden: GnuCOBOL rejects the program\n{x}", file=sys.stderr)
    except Fault as x:
        print(f"cobolden: {x}", file=sys.stderr)
    except (OSError, ValueError) as x:
        print(f"cobolden: {x}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
