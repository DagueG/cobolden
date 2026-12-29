"""Command line."""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import __version__
from .layout import LayoutError
from .machine import Fault, NotModelled
from .runner import BuildError, NotRun
from .source import SourceError
from .suite import ParseError, Project, check, gaps, generate, load, made_for, save


def _project(a: argparse.Namespace, dialect: str | None = None) -> Project:
    return Project(Path(a.program), _folders(a.copy), _folders(a.library), dialect or a.dialect, a.format).load()


def _common(p: argparse.ArgumentParser, program: bool = True) -> None:
    if program:
        p.add_argument("program", help="COBOL source")
    p.add_argument("-I", "--copy", action="append", default=[], metavar="DIR", help="copybook folder (repeat for several)")
    p.add_argument("-L", "--library", action="append", default=[], metavar="DIR", help="folder of the programs it calls")
    p.add_argument("--dialect", choices=("ibm", "gnu"), default="ibm")
    p.add_argument("--format", choices=("auto", "fixed", "free"), default="auto")


REFUSED = (ParseError, SourceError, LayoutError, NotModelled, BuildError, Fault, OSError, ValueError)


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
        print(f"{f.case} differs ({made_for(f.reason)})")
        for text in f.differences:
            print(f"    {text}")
    total = len(suite["cases"])
    print(f"{total - len(failures)} of {total} tests give the recorded result")
    return 1 if failures else 0


def _verify(a: argparse.Namespace, work: Path) -> int:
    from .migration import verify

    suite = load(Path(a.tests))
    if bool(a.command) == bool(a.cobj):
        raise ValueError("give the command that runs the translation, or the COBOL program with --cobj")
    java = None
    if a.cobj:
        from .cobj import Translated

        java = Translated(Project(Path(a.cobj), _folders(a.copy), _folders(a.library), suite.get("dialect", "ibm"), a.format).load(), suite, work)
    failures, skipped, ran = verify(suite, a.command, work, a.timeout, java)
    for f in failures[: a.show]:
        print(f"{f.case} differs ({made_for(f.reason)})")
        for text in f.differences:
            print(f"    {text}")
    if len(failures) > a.show:
        print(f"... and {len(failures) - a.show} more")
    print(f"{ran - len(failures)} of {ran} tests give the COBOL result" + (f"; {skipped} need a system failure and were skipped" if skipped else ""))
    left = gaps(suite) if not failures else []
    if left:
        print("These tests say nothing about:", *(f"  {x}" for x in left), sep="\n")
    return 1 if failures else 0


def _diff(a: argparse.Namespace, work: Path) -> int:
    import json

    from .diff import NotComparable, diff
    from .difftext import markdown, summary, text, to_json
    from .history import as_of, since

    if a.git is None and len(a.versions) != 2:
        print("cobolden: give two versions of a program, or --git REF and the programs", file=sys.stderr)
        return 2
    copy, library = _folders(a.copy), _folders(a.library)
    _folders(a.old_copy or [])
    past = since(Path(a.versions[0]) if a.versions else Path.cwd(), a.git) if a.git is not None else None
    pairs = [(a.versions[0], a.versions[1])] if past is None else [("", x) for x in a.versions or [_near(p) for p in past.programs]]
    say = (lambda x: print(x, file=sys.stderr, flush=True)) if a.verbose else (lambda x: None)
    results: list[dict[str, Any]] = []
    page = ""

    def left_out(path: str, status: str, reason: str) -> None:
        nonlocal page
        print(f"{path}: {reason}\n")
        page += f"### {Path(path).name}: {reason}\n\n"
        results.append({"program": Path(path).stem.upper(), "path": path, "status": status, "headline": reason, "changes": []})

    for n, (before, after) in enumerate(pairs):
        try:
            new = Project(Path(after), copy, library, a.dialect, a.format)
            old = Project(Path(before), [Path(x) for x in a.old_copy or a.copy], library, a.dialect, a.format) if past is None else as_of(
                new, past.start, work / "before", past.moved.get(Path(after).resolve()))
            result = diff(old.load(), new.load(), work / str(n), a.seconds, say)
        except (NotComparable, *REFUSED) as x:
            if past is None or a.versions and len(pairs) == 1:
                raise
            left_out(after, "not-compared", f"not compared, {_explained(x, work, a.git)}")
            continue
        print(text(result) + "\n" * (len(pairs) > 1))
        page += markdown(result) + "\n"
        results.append({**to_json(result), "path": after})
    if past is not None and not a.versions:
        for p in past.added:
            left_out(_near(p), "new", "new program, nothing to compare it with")
        for p in past.deleted:
            left_out(_near(p), "deleted", "deleted")
        if not results:
            print(f"no program changed since {a.git}")
    if len(results) > 1:
        print(summary(results))
        page = summary(results, True) + "\n\n" + page
    if a.json:
        Path(a.json).write_text(json.dumps(results[0] if past is None else results, indent=1) + "\n", encoding="utf-8")
    if a.markdown:
        Path(a.markdown).write_text(page, encoding="utf-8")
    found = {x["status"] for x in results}
    return 1 if "differs" in found else 3 if found & {"unsettled", "not-compared"} else 0


def _near(path: Path) -> str:
    """As the person would write it."""
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def _explained(x: Exception, work: Path = Path("/nowhere"), ref: str = "") -> str:
    text = str(x).replace(f"{(work / 'before').resolve()}/", f"{ref}:").replace(f"{work / 'before'}/", f"{ref}:").replace(f"{Path.cwd()}/", "")
    if isinstance(x, NotModelled):
        return f"{text} is not supported"
    if isinstance(x, BuildError) and not isinstance(x, NotRun):
        return f"GnuCOBOL rejects the program: {text}"
    if "copybook" in text and "not found" in text:
        text += "; give its folder with -I"
    return text


def _folders(names: list[str]) -> list[Path]:
    for name in names:
        if not Path(name).is_dir():
            raise ValueError(f"no folder {name}")
    return [Path(x) for x in names]


def _split(argv: list[str]) -> list[str]:
    """``verify SUITE java -cp classes Main``: what follows the suite belongs
    to the command, options included."""
    if argv[:1] != ["verify"] or "--" in argv:
        return argv
    k, seen = 1, False
    while k < len(argv):
        if argv[k] in ("--timeout", "--show", "--cobj", "-I", "--copy", "-L", "--library", "--format"):
            k += 2
        elif argv[k].startswith("-"):
            k += 1
        elif not seen:
            seen, k = True, k + 1
        else:
            return [*argv[:k], "--", *argv[k:]]
    return argv


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cobolden", description="Shows what a change to a COBOL program really changes, and writes the tests it does not have.")
    p.add_argument("--version", action="version", version=f"cobolden {__version__}")
    sub = p.add_subparsers(dest="action", required=True)
    g = sub.add_parser("generate", help="find inputs that take every branch and record what the program does")
    _common(g)
    g.add_argument("-o", "--output", metavar="FILE", help="suite to write (default: PROGRAM.tests.json)")
    g.add_argument("--seconds", type=float, default=60, help="time to search for branches (default: 60); looking for small mistakes can take as long again")
    g.add_argument("--quick", action="store_true", help="branches only, skip the search for small mistakes")
    g.add_argument("-v", "--verbose", action="store_true")
    g.set_defaults(run=_generate)
    c = sub.add_parser("check", help="run the program again and compare with a suite")
    _common(c)
    c.add_argument("tests", help="suite made by generate")
    c.set_defaults(run=_check)
    v = sub.add_parser("verify", help="run a translation, in any language, on the suite of the original")
    v.add_argument("tests")
    v.add_argument("command", nargs="*", metavar="COMMAND", help="what runs the translation, with its own options")
    v.add_argument("--cobj", metavar="PROGRAM", help="translate this COBOL program to Java with Hagane COBOL or opensource COBOL 4J, and check the result")
    v.add_argument("-I", "--copy", action="append", default=[], metavar="DIR", help="copybook folder, for --cobj")
    v.add_argument("-L", "--library", action="append", default=[], metavar="DIR", help="folder of the programs it calls, for --cobj")
    v.add_argument("--format", choices=("auto", "fixed", "free"), default="auto", help="of the source, for --cobj")
    v.add_argument("--timeout", type=float, default=20)
    v.add_argument("--show", type=int, default=5, metavar="N", help="failures to detail (default: 5)")
    v.set_defaults(run=_verify)
    d = sub.add_parser("diff", help="find an input on which two versions do not do the same thing")
    d.add_argument("versions", nargs="*", metavar="PROGRAM", help="the program before and after; with --git, programs as they are now")
    d.add_argument("--git", metavar="REF", help="compare with the commit where this branch left REF; without a program, every one that changed")
    _common(d, False)
    d.add_argument("--old-copy", action="append", metavar="DIR", help="copybook folder of the old version, when it is another one")
    d.add_argument("--seconds", type=float, default=60, help="time to spend on each program (default: 60)")
    d.add_argument("--json", metavar="FILE", help="write the result, inputs included")
    d.add_argument("--markdown", metavar="FILE", help="write a page for a pull request")
    d.add_argument("-v", "--verbose", action="store_true")
    d.set_defaults(run=_diff)
    s = sub.add_parser("mcp", help="serve these commands to an AI agent (Model Context Protocol)")
    s.set_defaults(run=lambda a, work: __import__("cobolden.mcp_server", fromlist=["serve"]).serve())
    given = _split(list(sys.argv[1:] if argv is None else argv))
    command = []
    if given[:1] == ["verify"] and "--" in given:  # argparse of Python 3.11 loses it after an option
        given, command = given[: given.index("--")], given[given.index("--") + 1 :]
    a = p.parse_args(given)
    a.command = command
    missing = [x for x in ("cobc", "gcc") if a.action in ("generate", "check", "diff") and shutil.which(x) is None]
    if missing:
        print(f"cobolden: {' and '.join(missing)} not found; install GnuCOBOL 3 and a C compiler", file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="cobolden-") as folder:
            return a.run(a, Path(folder))
    except (ParseError, SourceError, LayoutError) as x:
        print(f"cobolden: {_explained(x)}", file=sys.stderr)
    except NotModelled as x:
        print(f"cobolden: {x} is not supported", file=sys.stderr)
    except NotRun as x:
        print(f"cobolden: {x}", file=sys.stderr)
    except BuildError as x:
        from .cobj import translator

        print(f"cobolden: {translator() if type(x).__name__ == 'Rejected' else 'GnuCOBOL'} rejects the program\n{x}", file=sys.stderr)
    except Fault as x:
        print(f"cobolden: {x}", file=sys.stderr)
    except (OSError, ValueError) as x:
        print(f"cobolden: {x}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
