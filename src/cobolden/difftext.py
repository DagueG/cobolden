"""A comparison of two versions, in plain text and in Markdown."""

from __future__ import annotations

import re
from typing import Any

from .diff import Diff, Finding, Unit
from .suite import case_to_json

SHOWN = 12  # lines of code for each side of a change


def headline(d: Diff) -> str:
    n = len(d.changes)
    many = f"{n} change{'' if n == 1 else 's'}"
    if d.status == "same":
        if d.renamed:
            return f"nothing changed but {'a name' if len(d.renamed) == 1 else f'{len(d.renamed)} names'}: " + ", ".join(
                f"{a} is now {b}" for a, b in list(d.renamed.items())[:5]) + (", ..." if len(d.renamed) > 5 else "")
        return "nothing changed but comments or layout"
    if d.status == "differs":
        k = len(d.findings)
        return f"{many}, {k} difference{'' if k == 1 else 's'} in what the program does"
    if d.status == "unsettled":
        return f"{many}, not settled"
    return f"{many}, no difference found"


def code(d: Diff, unit: list[int]) -> list[str]:
    """The lines before and after, without the margin they share."""
    out = []
    for k in unit:
        c = d.changes[k]
        sides = [(sign, [(n, text.expandtabs()[:72].rstrip()) for n, text in enumerate(lines, first) if text.strip()])
                 for sign, lines, (first, _) in (("-", c.old_text, c.old), ("+", c.new_text, c.new))]
        pad = min((len(t[6:]) - len(t[6:].lstrip()) for _, kept in sides for _, t in kept if t[6:].strip()), default=0)
        for sign, kept in sides:
            out += [f"{sign}{n:>5}  {text[6 + pad:]}" for n, text in kept[:SHOWN]]
            if len(kept) > SHOWN:
                out.append(f"{sign}       ... {len(kept) - SHOWN} more lines")
    return out


def where(d: Diff, unit: list[int]) -> str:
    names = {d.changes[k].name for k in unit}
    main = d.changes[unit[0]].name
    lines = ", ".join(str(d.changes[k].line) for k in unit[:6]) + (", ..." if len(unit) > 6 else "")
    return f"line{'' if len(unit) == 1 else 's'} {lines}" + (f" of {main}" if len(names) == 1 and main != d.main else "")


def _runs(given: list[Any]) -> list[Any]:
    """Records of which only the key matters, one after the other, on one line."""
    out: list[Any] = []
    for place, rows in given:
        name, _, n = place.rpartition(" record ")
        only_key = bool(name) and len(rows) == 1 and rows[0][2] == "key"
        last = out[-1] if out else None
        if only_key and last is not None and last[0] == name and last[1][0][0] == rows[0][0]:
            last[1][0][1] = last[1][0][1].split(" to ")[0] + f" to {rows[0][1]}"
            last[2] += 1
        elif only_key:
            out.append([name, [list(rows[0])], 1, place])
        else:
            out.append([place, rows, 1, place])
    return [(f"{x[0]}, {x[2]} records" if x[2] > 1 else x[3], x[1]) for x in out]


def given_lines(f: Finding) -> list[str]:
    out = []
    for place, rows in _runs(f.given):
        if not rows:
            out.append(place)
        for name, value, note in rows:
            where = place.removesuffix(f" {name}") if place == f"Parameter {name}" else f"{place},"
            out.append(f"{where} {name} = {value}" + (f"   ({note})" if note and note != "key" else ""))
    return out


def notes(f: Finding, many: bool) -> list[str]:
    out = []
    if f.cut:
        out.append("Only seen when a result is too long for its field: extreme amounts.")
    if any(name for _, rows in f.given for *_, name in rows if name != "key"):
        out.append("Limits hold with the rest of the input as shown.")
    if f.confirmed:
        out.append("Confirmed: both versions were run in GnuCOBOL" + (", the new one with this change alone." if f.alone else "."))
    else:
        out.append(f"Not confirmed. {f.unchecked}")
    return out


def limits(d: Diff) -> list[str]:
    out = [f"{d.inputs} inputs were run on both versions in {d.seconds:.0f} s" + (f", with up to {d.longest} records in a file." if d.longest else ".")]
    if d.dropped:
        out.append(f"{d.dropped} more were left out: they calculate with bytes that are not a number, use a part of a table that does not exist, or never end.")
    if d.refuted:
        out.append(f"{d.refuted} more differed on our machine and not in GnuCOBOL, which has the last word.")
    if d.called:
        out.append("The program is called once for each input: what it keeps from one call to the next was not tried.")
    if d.status in ("none", "unsettled") or any(u.finding is None for u in d.units):
        out.append("This is a search, not a proof: no difference found does not mean there is none.")
    return out


def quiet(d: Diff, u: Unit) -> list[str]:
    if u.dead:
        return ["No statement uses it."]
    if u.nowhere:
        return ["No path of the program leads there."]
    if u.undone:
        return ["On its own it would change the result; with the other changes no difference was found."]
    if u.open:
        return ["Not settled:", *(f"  {x}" for x in u.open[:8]), *([f"  ... and {len(u.open) - 8} more"] if len(u.open) > 8 else [])]
    return [f"No difference found on the {u.tried} inputs that run it."]


def ordered(d: Diff) -> list[tuple[list[int], Finding | Unit]]:
    """Differences first, those that need extreme values after the others."""
    found: list[tuple[list[int], Any]] = [(f.changes, f) for f in sorted(d.findings, key=lambda f: f.cut)]
    return found + [(u.changes, u) for u in sorted(d.units, key=lambda u: not u.open)
                    if u.finding is None and not any(set(u.changes) <= set(f.changes) for f in d.extra)]


def text(d: Diff) -> str:
    out = [f"{d.program}: {headline(d)}"]
    for changes, x in ordered(d):
        out += ["", where(d, changes)[0].upper() + where(d, changes)[1:]]
        out += [f"  {line}" for line in code(d, changes)]
        if isinstance(x, Finding):
            out += ["  With", *(f"    {line}" for line in given_lines(x) or ["any input"])]
            out += ["  Result", *(f"    {line}" for line in x.texts)]
            out += [f"  {line}" for line in notes(x, len(d.changes) > 1)]
        else:
            out += [f"  {line}" for line in quiet(d, x)]
    if d.status != "same":
        out += ["", *limits(d)]
    return "\n".join(out)


def _cells(line: str) -> tuple[str, str, str]:
    m = re.match(r"(.*?):? ?before (.*), after (.*)$", line, re.DOTALL)
    return (m.group(1) or "next step", m.group(2), m.group(3)) if m else (line, "", "")


def _escape(x: str) -> str:
    return x.replace("|", "\\|").replace("<", "&lt;").strip()


def markdown(d: Diff) -> str:
    """For the comment of a pull request."""
    out = [f"### {d.program}: {headline(d)}", ""]
    for changes, x in ordered(d):
        place = where(d, changes)
        out += [f"**{place[0].upper() + place[1:]}**", "", "```diff", *code(d, changes), "```", ""]
        if isinstance(x, Finding):
            out += ["Input that shows it:", "", *(f"- {_escape(line)}" for line in given_lines(x) or ["any"]), "", "| | Before | After |", "|---|---|---|"]
            out += [f"| {' | '.join(map(_escape, _cells(line)))} |" for line in x.texts]
            out += ["", " ".join(notes(x, len(d.changes) > 1)), ""]
        else:
            out += [*(line.strip() if n == 0 else f"- {line.strip()}" for n, line in enumerate(quiet(d, x))), ""]
    if d.status != "same":
        out += [f"<sub>{' '.join(limits(d))}</sub>", ""]
    return "\n".join(out)


def to_json(d: Diff) -> dict[str, Any]:
    def shown(changes: list[int], x: Finding | Unit) -> dict[str, Any]:
        out: dict[str, Any] = {"where": where(d, changes), "code": code(d, changes)}
        if isinstance(x, Finding):
            return out | {"differs": True, "given": x.given, "result": [list(_cells(t)) for t in x.texts], "extreme": x.cut, "confirmed": x.confirmed,
                          "unchecked": x.unchecked, "alone": x.alone, "input": case_to_json(x.case), "before": x.before, "after": x.after,
                          "notes": notes(x, len(d.changes) > 1)}
        return out | {"differs": False, "inputs": x.tried, "unsettled": x.open, "notes": quiet(d, x)}

    return {"program": d.program, "status": d.status, "headline": headline(d), "changes": [shown(c, x) for c, x in ordered(d)],
            "inputs": d.inputs, "left_out": d.dropped, "refuted": d.refuted, "renamed": d.renamed, "longest": d.longest, "seconds": round(d.seconds, 1), "limits": limits(d) if d.changes else []}


TOLD = {"differs": "with a difference", "unsettled": "not settled", "not-compared": "not compared", "none": "without difference found", "same": "unchanged",
        "new": "new", "deleted": "deleted"}


def summary(results: list[dict[str, Any]], page: bool = False) -> str:
    """The first thing to read when several programs changed."""
    count = {k: sum(r["status"] == k for r in results) for k in TOLD}
    line = f"{len(results)} programs: " + ", ".join(f"{count[k]} {v}" for k, v in TOLD.items() if count[k])
    if not page:
        return line
    rows = sorted(results, key=lambda r: list(TOLD).index(r["status"]))
    return "\n".join([f"**{line}**", "", "| Program | |", "|---|---|", *(f"| {r['program']} | {_escape(r['headline'])} |" for r in rows)])
