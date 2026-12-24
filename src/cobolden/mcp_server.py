"""Model Context Protocol server, so that an agent can use the tool while it
changes or translates a program.

A small JSON-RPC loop over standard input and output, without dependency.
"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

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
        "Do this before changing the program.",
     "inputSchema": {"type": "object", "required": ["program", "suite"], "properties": {
         **_PROGRAM, "suite": {"type": "string", "description": "JSON file to write"},
         "seconds": {"type": "number", "default": 60, "description": "Search time"}}}},
    {"name": "check_program", "description":
        "Run a COBOL program on a recorded suite and list every difference, field by field. Do this after changing the program.",
     "inputSchema": {"type": "object", "required": ["program", "suite"], "properties": {**_PROGRAM, "suite": {"type": "string"}}}},
    {"name": "verify_translation", "description":
        "Run a translation of the program (any language) on the suite of the original and list every difference.",
     "inputSchema": {"type": "object", "required": ["suite", "command"], "properties": {
         "suite": {"type": "string"}, "command": {"type": "array", "items": {"type": "string"}, "description": "Command that runs the translation"}}}},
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
    lines = [f"{total - len(failures)} of {total} tests give the recorded result."]
    if skipped:
        lines.append(f"{skipped} tests need a system failure and were skipped.")
    for f in failures[:12]:
        lines.append(f"\n{f.case} ({f.reason or 'first run'})")
        lines += [f"  {x}" for x in f.differences]
    if len(failures) > 12:
        lines.append(f"\n... and {len(failures) - 12} more")
    return "\n".join(lines)


def call(name: str, a: dict[str, Any], work: Path) -> str:
    from .migration import verify
    from .report import describe_case
    from .suite import check, generate, load, save

    if name == "generate_tests":
        suite = generate(_project(a), work, float(a.get("seconds", 60)))
        save(suite, Path(a["suite"]))
        c = suite["coverage"]
        text = (f"{len(suite['cases'])} tests written to {a['suite']}. Lines {c['lines_hit']}/{c['lines']}, "
                f"branches {c['branches_hit']}/{c['branches']}.")
        for f in suite["findings"]:
            text += f"\nLook at line {f['line']}: {f['text']}"
        return text
    suite = load(Path(a["suite"]))
    if name == "check_program":
        return _failures(check(_project(a, suite["dialect"]), suite, work), len(suite["cases"]))
    if name == "verify_translation":
        failures, skipped, ran = verify(suite, a["command"], work)
        return _failures(failures, ran, skipped)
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
        return "\n".join(lines)
    raise ValueError(f"unknown tool {name}")


def handle(message: dict[str, Any], work: Path) -> dict[str, Any] | None:
    method, identifier = message.get("method"), message.get("id")
    if identifier is None:
        return None  # a notification
    result: dict[str, Any]
    if method == "initialize":
        result = {"protocolVersion": message.get("params", {}).get("protocolVersion", VERSION), "capabilities": {"tools": {}},
                  "serverInfo": {"name": "cobolden", "version": "0.1.0"}}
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
            result = {"content": [{"type": "text", "text": f"{type(x).__name__}: {x}"}], "isError": True}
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
