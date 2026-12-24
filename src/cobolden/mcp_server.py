"""Model Context Protocol server, so that an agent can use the tool while it
changes or translates a program.

A small JSON-RPC loop over standard input and output, without dependency.
"""

from __future__ import annotations

import json
import shlex
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

from . import __version__

VERSION = "2025-06-18"

_PROGRAM = {
    "program": {"type": "string", "description": "Path of the COBOL source"},
    "copy_dirs": {"type": "array", "items": {"type": "string"}, "description": "Copybook folders"},
    "library_dirs": {"type": "array", "items": {"type": "string"}, "description": "Folders of the programs it calls"},
    "dialect": {"type": "string", "enum": ["ibm", "gnu"], "default": "ibm"},
}
TOOLS = [
    {"name": "generate_tests", "description":
        "Record what a COBOL program does. Searches for inputs that take every branch, runs them under GnuCOBOL and writes a suite. "
        "Do this before changing or translating the program. Takes one to three minutes for each minute of search.",
     "inputSchema": {"type": "object", "required": ["program", "suite"], "properties": {
         **_PROGRAM, "suite": {"type": "string", "description": "JSON file to write"},
         "seconds": {"type": "number", "default": 60, "description": "Search time; 20 is enough for a small program"}}}},
    {"name": "check_program", "description":
        "Run a COBOL program on a recorded suite and list every difference, field by field. Do this after changing the program.",
     "inputSchema": {"type": "object", "required": ["program", "suite"], "properties": {**_PROGRAM, "suite": {"type": "string"}}}},
    {"name": "compare_versions", "description":
        "Search for an input on which two versions of a COBOL program do not do the same thing. For each change: the input, and the result before "
        "and after, checked in GnuCOBOL; or what the search did not settle. Do this after a refactoring, or to see what an added rule really does. "
        "Tests recorded earlier cannot show a rule that was added. Give old or git. Takes about one minute.",
     "inputSchema": {"type": "object", "required": ["program"], "properties": {
         **_PROGRAM, "old": {"type": "string", "description": "Source before the change"},
         "git": {"type": "string", "description": "Or the commit or branch that holds it"},
         "seconds": {"type": "number", "default": 60}}}},
    {"name": "verify_translation", "description":
        "Run a translation of the program (any language) on the suite of the original and list every difference. When all pass, it lists what the "
        "tests do not cover. The command runs once for each test, in an empty folder that holds the input files under the names of the ASSIGN "
        "clauses, and must leave its output files there. Files are plain records of fixed length one after the other, without separator (indexed "
        "ones in key order); a file whose records vary has 2 bytes of length, big endian, and 2 zero bytes before each; line sequential files end "
        "each line with a newline. Numbers keep their COBOL form: packed decimal (COMP-3) ends with the sign C, D or F, binary (COMP) is big "
        "endian. Text is ASCII. Displayed lines go to standard output, RETURN-CODE is the exit code, an abend is any other than 0. "
        "FUNCTION CURRENT-DATE is in the variable COBOLDEN_NOW.",
     "inputSchema": {"type": "object", "required": ["suite", "command"], "properties": {
         "suite": {"type": "string"}, "command": {"type": "array", "items": {"type": "string"}, "description": "Command that runs the translation, such as [\"python3\", \"late_fee.py\"]"}}}},
    {"name": "show_case", "description": "Inputs and recorded result of one test, with field names.",
     "inputSchema": {"type": "object", "required": ["suite", "case"], "properties": {"suite": {"type": "string"}, "case": {"type": "string"}}}},
    {"name": "show_coverage", "description": "What a suite covers: lines and branches never taken, small mistakes it would not notice.",
     "inputSchema": {"type": "object", "required": ["suite"], "properties": {"suite": {"type": "string"}}}},
]


def _project(a: dict[str, Any], dialect: str = "ibm") -> Any:
    from .suite import Project

    return Project(Path(a["program"]), [Path(x) for x in a.get("copy_dirs", [])], [Path(x) for x in a.get("library_dirs", [])],
                   a.get("dialect", dialect)).load()


def _failures(failures: list[Any], total: int, skipped: int = 0) -> str:
    from .suite import made_for

    lines = [f"{total - len(failures)} of {total} tests give the recorded result."]
    if skipped:
        lines.append(f"{skipped} tests need a system failure and were skipped.")
    for f in failures[:12]:
        lines.append(f"\n{f.case} ({made_for(f.reason)})")
        lines += [f"  {x}" for x in f.differences]
    if len(failures) > 12:
        lines.append(f"\n... and {len(failures) - 12} more")
    return "\n".join(lines)


def _checked(name: str, a: dict[str, Any]) -> dict[str, Any]:
    """The arguments, or what is wrong with them, before any work is done."""
    tool = next((t for t in TOOLS if t["name"] == name), None)
    if tool is None:
        raise ValueError(f"no tool {name}; there are {', '.join(t['name'] for t in TOOLS)}")
    known: dict[str, Any] = tool["inputSchema"]["properties"]  # type: ignore[index]
    wrong = [f"{x} is missing" for x in tool["inputSchema"]["required"] if not a.get(x)]  # type: ignore[index]
    wrong += [f"{x} is unknown (there are {', '.join(known)})" for x in a if x not in known]
    if name == "compare_versions" and not (a.get("old") or a.get("git")):
        wrong.append("give old, the source before the change, or git, the commit that holds it")
    for x in ("program", "old") + (("suite",) if name != "generate_tests" else ()):
        if a.get(x) and x in known and not Path(a[x]).is_file():
            wrong.append(f"{x}: no file {a[x]} from {Path.cwd()}")
    if wrong:
        raise ValueError("; ".join(wrong))
    split = {x: shlex.split(a[x]) if x == "command" else [a[x]] for x in ("command", "copy_dirs", "library_dirs") if isinstance(a.get(x), str)}
    return {**a, **split}


def call(name: str, a: dict[str, Any], work: Path) -> str:
    from .migration import verify
    from .report import describe_case
    from .suite import check, gaps, generate, load, save

    a = _checked(name, a)
    if name == "generate_tests":
        suite = generate(_project(a), work, float(a.get("seconds", 60)))
        save(suite, Path(a["suite"]))
        c = suite["coverage"]
        text = (f"{len(suite['cases'])} tests written to {a['suite']}. Lines {c['lines_hit']}/{c['lines']}, "
                f"branches {c['branches_hit']}/{c['branches']}.")
        for f in suite["findings"]:
            text += f"\nLook at line {f['line']}: {f['text']}"
        return text
    if name == "compare_versions":
        from .diff import diff
        from .difftext import text
        from .history import as_of, since

        new = _project(a)
        if a.get("old"):
            old = _project({**a, "program": a["old"]})
        else:
            past = since(new.source.resolve().parent, a["git"])
            old = as_of(new, past.start, work / f"before-{time.time_ns()}", past.moved.get(new.source.resolve())).load()
        return text(diff(old, new, work / f"diff-{time.time_ns()}", float(a.get("seconds", 60))))
    suite = load(Path(a["suite"]))
    if name == "check_program":
        return _failures(check(_project(a, suite["dialect"]), suite, work), len(suite["cases"]))
    if name == "verify_translation":
        failures, skipped, ran = verify(suite, a["command"], work)
        left = gaps(suite) if not failures else []
        return _failures(failures, ran, skipped) + ("\nThese tests say nothing about:\n" + "\n".join(f"  {x}" for x in left) if left else "")
    if name == "show_case":
        row = next((r for r in suite["cases"] if r["name"] == a["case"]), None)
        if row is None:
            raise ValueError(f"no case {a['case']}; there are {len(suite['cases'])}, from case-001")
        return describe_case(row, suite)
    if name == "show_coverage":
        c, m = suite["coverage"], suite["mutants"]
        lines = [f"Lines {c['lines_hit']}/{c['lines']}, branches {c['branches_hit']}/{c['branches']}."]
        lines += [f"line {x['line']} of {x['file']}: {x['verb']} never {x['way']}" for x in c["missing"][:60]]
        if m:
            lines.append(f"{m['caught']} of {m['total']} small mistakes make a test fail. Not noticed:")
            lines += [f"line {x['line']}: {x['verb']} {x['what']}" for x in m["survivors"][:40]]
        lines += [x for x in gaps(suite, 1000) if " only with entr" in x]
        return "\n".join(lines)
    raise ValueError(f"unknown tool {name}")


def handle(message: dict[str, Any], work: Path) -> dict[str, Any] | None:
    method, identifier = message.get("method"), message.get("id")
    if identifier is None:
        return None  # a notification
    result: dict[str, Any]
    if method == "initialize":
        result = {"protocolVersion": message.get("params", {}).get("protocolVersion", VERSION), "capabilities": {"tools": {}},
                  "serverInfo": {"name": "cobolden", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params", {})
        try:
            result = {"content": [{"type": "text", "text": call(params["name"], params.get("arguments", {}), work)}]}
        except Exception as x:  # the agent needs the reason, not a dead server
            print(traceback.format_exc(), file=sys.stderr)
            result = {"content": [{"type": "text", "text": str(x) if isinstance(x, (ValueError, OSError)) else f"{type(x).__name__}: {x}"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": identifier, "result": result}


def serve() -> int:
    with tempfile.TemporaryDirectory(prefix="cobolden-") as folder:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                answer: dict[str, Any] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}}
            else:
                answer = handle(message, Path(folder))
            if answer is not None:
                print(json.dumps(answer), flush=True)
    return 0
