"""The report: a program listing on which the tests can be read."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .cics import NAMES
from .suite import Project, get, number_text

KEYS = {"'": "Enter", "_": "Clear", "%": "PA1", ">": "PA2", ",": "PA3", ":": "PF10", "#": "PF11", "@": "PF12",
        **{str(n): f"PF{n}" for n in range(1, 10)}, **{c: f"PF{n}" for n, c in enumerate("ABCDEFGHI", 13)}, "[": "PF22", ".": "PF23", "<": "PF24"}


def readable(data: bytes) -> str:
    """A field value for people."""
    text = data.rstrip(b" \0")
    if not text:
        return "blank" if data.strip(b"\0") else "empty" if data else ""
    if all(32 <= c < 127 for c in text):
        return text.decode("ascii")
    if len(data) <= 8 and data[-1] & 0x0F in (12, 13, 15) and data.hex()[:-1].isdigit():
        return ("-" if data[-1] & 0x0F == 13 else "") + (data.hex()[:-1].lstrip("0") or "0")
    if len(data) in (2, 4) and not any(32 <= c < 127 for c in data):
        return str(int.from_bytes(data, "big", signed=True))
    return "X'" + data.hex().upper()[:64] + ("..." if len(data) > 32 else "") + "'"


def fields(data: bytes, layout: list[Any], important: set[str], prefix: str, skip_empty: bool = False) -> list[list[Any]]:
    """[name, value, matters] for each field worth showing."""
    if not layout:
        return [["whole record", readable(data), True]]
    out = []
    for offset, size, name, numeric in layout:
        value = data[offset : offset + size]
        if skip_empty and not value.strip(b"\0 "):
            continue
        matters = f"{prefix}.{name}" in important
        text = number_text(value, numeric) if numeric and len(value) == size else None
        out.append([name, text or readable(value), matters])
    return out


def describe(row: dict[str, Any], suite: dict[str, Any]) -> dict[str, Any]:
    """One test, ready to show."""
    important, layouts = set(row.get("matters", ())), suite["layouts"]
    given: list[Any] = []
    for name, f in row["files"].items():
        if not f["present"]:
            given.append([f"{name} does not exist", []])
        elif not f["records"]:
            given.append([f"{name} is empty", []])
        elif len(f["records"]) > 8:
            given.append([f"{name}, {len(f['records'])} records", []])
        else:
            for n, r in enumerate(f["records"], 1):
                given.append([f"{name} record {n}", fields(get(r) or b"", layouts.get(name, []), important, f"{name}[{n}]")])
    online = "COMMAREA" in layouts
    for n, text in enumerate(row.get("args", []), 1):
        data = get(text) or b""
        if online and n == 1:
            at = suite["aid"]
            given.append([f"Key pressed: {KEYS.get(chr(data[at]), 'any other')}", []])
        elif online:
            given.append(["Communication area" if data else "No communication area (first screen)",
                          fields(data, layouts["COMMAREA"], important, "COMMAREA", True) if data else []])
        else:
            given.append([f"Argument {n}", [["value", readable(data), True]]])
    for n, text in enumerate(row.get("stdin", []), 1):
        given.append([f"Input line {n}", [["value", readable(get(text) or b""), True]]])
    for name, n, k, text in row.get("replies", []):
        data = get(text) or b""
        if name == "SCREEN":
            typed = fields(data, layouts.get("SCREEN", []), important, f"SCREEN {n}", True)
            given.append([f"Screen {n} as typed", typed or [["all fields", "empty", True]]])
        else:
            text = " ".join(readable(data).split())
            given.append([f"{name} call {n} returns, area {k + 1}", [["value", text if len(text) <= 60 else text[:57] + "...", True]]])
    for name, verb, n, status in row.get("faults", []):
        command = name.replace("-", " ")
        given.append([f"CICS {command} {n} answers {NAMES.get(int(status), status)}" if verb == "CICS" else
                      f"SQL {command} {n} answers {status}" if verb == "SQL" else
                      f"CICS {command} {n} gives RESP2 = {status}" if verb == "RESP2" else
                      f"SQL {command} {n} gives SQLERRD(3) = {status}" if verb == "SQLERRD" else
                      f"{verb.capitalize()} {n} of {name} answers {status}", []])
    e = row["expected"]
    ending = {"normal": f"Ends with return code {e['code']}", "abend": f"Abends with code {e['code']}", "loop": "Never ends",
              "fault": "Crashes"}.get(e["ending"], e["ending"])
    if row.get("execs") and row["execs"][-1][0].startswith("CICS") and e["ending"] == "normal":
        ending = f"The task ends with {row['execs'][-1][0]}"
    then: list[Any] = [[ending, []]]
    if e["stdout"]:
        then.append(["Prints", [["", readable(get(x) or b"") if x else "", False] for x in e["stdout"][:40]]])
    for name, records in e.get("files", {}).items():
        before = row["files"].get(name)
        old = before["records"] if before and before["present"] else None
        if records is None or records == old:
            continue
        changed = [r for r in records if old is None or r not in old]
        then.append([f"{name}: {len(records)} record{'' if len(records) == 1 else 's'}" + (f", {len(changed)} new or changed" if old else " written"), []])
        for r in changed[:4]:
            was = None
            if old and before and before["keys"]:
                o, s = before["keys"][0]
                was = next((x for x in map(get, old) if x and x[o : o + s] == (get(r) or b"")[o : o + s]), None)
            shown = fields(get(r) or b"", layouts.get(name, []), set(), name)
            if was is not None:
                previous = fields(was, layouts.get(name, []), set(), name)
                shown = [[a[0], f"{b[1]} becomes {a[1]}", True] for a, b in zip(shown, previous) if a[1] != b[1]]
            then.append([f"{name} record {records.index(r) + 1}", shown])
    for (command, _, names, sizes, *_), seen in zip(row.get("execs", []), e.get("seen", [])):
        data, at, shown = get(seen) or b"", 0, []
        for name, size in zip(names, sizes):
            area = data[at : at + size]
            at += size
            if name in ("FROM", "COMMAREA"):
                layout = [x for x in suite["areas"].get(f"{command} {name}", []) if not (command == "CICS SEND MAP" and x[1] < 3)]
                messages = {f"{name}.{x[2]}" for x in layout if "MSG" in x[2] or "MESSAGE" in x[2]}
                shown += fields(area, layout, messages, name, True) if layout else [[name, readable(area), False]]
            elif name in ("DATASET", "FILE", "PROGRAM", "TRANSID", "RIDFLD") or name.startswith(":"):
                shown.append([name[1:] if name.startswith(":") else name.lower(), readable(area), True])
        then.append([command, shown])
    return {"name": row["name"], "reason": row["reason"] or "a first ordinary run", "lines": row.get("lines", []), "given": given, "then": then}


def describe_case(row: dict[str, Any], suite: dict[str, Any]) -> str:
    """The same as text, for a terminal or an agent."""
    d = describe(row, suite)
    out = [f"{d['name']}: {d['reason']}", "", "Given"]
    for part, title in ((d["given"], None), (d["then"], "Then")):
        if title:
            out += ["", title]
        for head, rows in part:
            out.append(f"  {head}")
            out += [f"    {'*' if matters else ' '} {name + ' ' if name else ''}{value}" for name, value, matters in rows]
    out += ["", "* took part in a decision of the program"]
    return "\n".join(out)


def write_report(suite: dict[str, Any], project: Project, path: Path) -> None:
    source = project.source.read_text(encoding="latin-1").splitlines()
    c, m = suite["coverage"], suite["mutants"]
    here = project.source.name
    notes: dict[int, list[str]] = {}
    for x in c["missing"]:
        if x["file"] == here:
            notes.setdefault(x["line"], []).append(f"{x['verb']}: {x['way']} never happens in the tests")
    for x in (m or {}).get("survivors", ()):
        notes.setdefault(x["line"], []).append(f"no test notices: {x['verb']} {x['what']}")
    for x in suite["findings"]:
        notes.setdefault(x["line"], []).insert(0, ("" if x["kind"] == "data" else "! ") + x["text"])
    data = {
        "start": next((n for n, line in enumerate(source) if "PROCEDURE DIVISION" in " ".join(line.upper().split())
                       and line[6:7] not in ("*", "/")), 0),
        "source": [line.expandtabs(8).rstrip()[:100] for line in source], "missed": c["missed_lines"], "notes": notes,
        "cases": [describe(r, suite) for r in suite["cases"]],
    }
    share = 100 * c["lines_hit"] / max(1, c["lines"])
    facts = [f"{len(suite['cases'])} tests run {c['lines_hit']} of its {c['lines']} statement lines ({share:.0f} %) "
             f"and take {c['branches_hit']} of its {c['branches']} branches."]
    if m and m["total"]:
        facts.append(f"Of {m['total']} small mistakes slipped into the program, {m['caught']} make a test fail."
                     + (f" This is a sample: {m['tried']} were tried out of {m['possible']}." if m["tried"] < m["possible"] else ""))
    alerts = sum(x["kind"] != "data" for x in suite["findings"])
    if alerts:
        facts.append(f"{alerts} line{' deserves' if alerts == 1 else 's deserve'} a look, marked in red.")
    if suite["disagreements"]:
        facts.append(f"{len(suite['disagreements'])} more cases were left out because our machine and GnuCOBOL disagree on them.")
    page = (TEMPLATE.replace("{{title}}", html.escape(suite["program"])).replace("{{facts}}", html.escape(" ".join(facts)))
            .replace("{{data}}", json.dumps(data, ensure_ascii=True).replace("</", "<\\/")))
    path.write_text(page, encoding="utf-8")


TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{title}} tests</title>
<style>
:root{--paper:#fcfdfb;--bar:#d9ecdc;--bar-strong:#a9d3b0;--ink:#17251d;--soft:#5c6d63;--rule:#c3d0c6;--pencil:#b3202c;--pen:#23489c;--desk:#e7ebe6}
*{box-sizing:border-box}
html{background:var(--desk);color:var(--ink);font:16px/1.5 "IBM Plex Sans","Helvetica Neue",Arial,sans-serif}
body{margin:0;display:grid;grid-template-columns:minmax(0,1fr) minmax(320px,30rem);min-height:100vh}
main{background:var(--paper);border-right:1px solid var(--rule);
 background-image:radial-gradient(circle at 14px 12px,var(--desk) 5px,transparent 5.6px),linear-gradient(90deg,transparent 27px,var(--rule) 27px,var(--rule) 28px,transparent 28px);
 background-size:28px 24px,100% 100%;background-repeat:repeat-y,no-repeat;padding-left:28px;min-width:0}
header{padding:2.25rem 1.5rem 1.75rem;max-width:44rem}
h1{font-size:2.6rem;line-height:1.05;font-weight:600;margin:0 0 .8rem;letter-spacing:-.01em;overflow-wrap:anywhere}
header p{margin:0;color:var(--ink);max-width:38rem}
.legend{display:flex;flex-wrap:wrap;gap:.35rem 1.4rem;margin-top:1rem;font-size:.875rem;color:var(--soft)}
.legend i{display:inline-block;width:2.2rem;height:.95em;vertical-align:-.12em;margin-right:.45rem;border:1px solid var(--rule)}
ol{list-style:none;margin:0;padding:0 0 3rem;font:13px/20px "IBM Plex Mono",Menlo,Consolas,monospace;overflow-x:auto}
[hidden]{display:none!important}
li{display:flex;white-space:pre;min-width:max-content;border-left:4px solid transparent}
li b{font-weight:400;width:3.4rem;padding-right:.8rem;text-align:right;color:var(--soft);flex:none;user-select:none}
li.hit{background:var(--bar)}li.on{background:var(--bar-strong)}
li.missed{color:var(--pencil)}li.missed b{color:var(--pencil)}
li.noted{border-left-color:var(--pen)}li.alert{border-left-color:var(--pencil)}
li.can{cursor:pointer}li.can:hover b{color:var(--ink);text-decoration:underline}
li.picked{outline:2px solid var(--pen);outline-offset:-2px}
aside{position:sticky;top:0;height:100vh;overflow-y:auto;padding:1.5rem 1.5rem 3rem;background:var(--desk)}
aside h2{font-size:1.15rem;font-weight:600;margin:0 0 .3rem}aside>p{margin:0 0 1rem;color:var(--soft);font-size:.9375rem}
button{font:inherit;color:inherit;background:none;border:0;padding:0;text-align:left;cursor:pointer}
.case{display:grid;grid-template-columns:4.6rem 1fr;gap:.2rem .6rem;width:100%;padding:.5rem 0;border-top:1px solid var(--rule);font-size:.9375rem;line-height:1.4}
.case span:first-child{color:var(--pen);font-variant-numeric:tabular-nums}.case:hover span:first-child{text-decoration:underline}
.above{color:var(--pen);margin:0 1.5rem 1rem}.above:hover{text-decoration:underline}
.back{color:var(--pen);margin-bottom:1rem}.back:hover{text-decoration:underline}
:focus-visible{outline:2px solid var(--pen);outline-offset:2px}
h3{font-size:1rem;font-weight:600;margin:1.4rem 0 .2rem}
.head{margin:.7rem 0 .15rem;font-weight:500}
table{border-collapse:collapse;width:100%;font-size:.875rem;line-height:1.35}td{padding:.16rem 0;vertical-align:top;overflow-wrap:anywhere}
td:first-child{width:46%;padding-right:.8rem;color:var(--soft)}tr.m td{color:var(--ink)}tr.m td:last-child{font-weight:600}
td:only-child{font:12.5px/1.45 "IBM Plex Mono",Menlo,Consolas,monospace;white-space:pre-wrap;color:var(--ink)}
details{margin-top:.2rem}summary{color:var(--pen);font-size:.875rem;cursor:pointer}
.note{border-left:4px solid var(--pen);padding:.1rem 0 .1rem .7rem;margin:.5rem 0;font-size:.9375rem}.note.alert{border-color:var(--pencil)}
@media (max-width:900px){body{display:block}aside{position:fixed;inset:auto 0 0;height:46vh;border-top:2px solid var(--ink)}ol{padding-bottom:48vh}h1{font-size:2rem}}
@media print{aside{display:none}body{display:block}}
</style></head><body>
<main><header><h1>{{title}}</h1><p>{{facts}}</p>
<div class="legend"><span><i style="background:var(--bar)"></i>run by a test</span><span><i style="background:var(--paper)"></i>no statement</span><span style="color:var(--pencil)">red text: never run</span></div></header>
<button class="above" id="above"></button><ol id="listing"></ol></main>
<aside id="side" aria-live="polite"></aside>
<script id="data" type="application/json">{{data}}</script>
<script>
const D=JSON.parse(document.getElementById('data').textContent),list=document.getElementById('listing'),side=document.getElementById('side');
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e};
const spread=r=>r.flatMap(x=>Array.isArray(x)?Array.from({length:x[1]-x[0]+1},(_,i)=>x[0]+i):[x]);
const missed=new Set(D.missed),by=new Map();
D.cases.forEach(c=>{c.set=new Set(spread(c.lines));c.set.forEach(n=>{if(!by.has(n))by.set(n,[]);by.get(n).push(c)})});
const rows=D.source.map((text,i)=>{const n=i+1,li=el('li');li.append(el('b','',n),el('span','',text||' '));
 const note=D.notes[n];if(by.has(n))li.classList.add('hit');if(missed.has(n))li.classList.add('missed');
 if(note)li.classList.add(note[0].startsWith('! ')?'alert':'noted');
 if(by.has(n)||missed.has(n)||note){li.classList.add('can');li.tabIndex=0;li.onclick=()=>line(n);li.onkeydown=e=>{if(e.key==='Enter')line(n)}}
 list.append(li);return li});
const above=document.getElementById('above');let folded=D.start>1;
const fold=()=>{for(let i=0;i<D.start;i++)rows[i].hidden=folded;above.hidden=D.start<2;above.textContent=(folded?'Show':'Hide')+' the '+D.start+' lines before the procedure division'};
above.onclick=()=>{folded=!folded;fold()};fold();
let picked;const clear=()=>{rows.forEach(r=>r.classList.remove('on'));if(picked)picked.classList.remove('picked');picked=null};
const item=c=>{const b=el('button','case');b.append(el('span','',c.name),el('span','',c.reason));b.onclick=()=>show(c);return b};
const back=()=>{const b=el('button','back','All tests');b.onclick=home;return b};
function home(){clear();side.replaceChildren(el('h2','',D.cases.length+' tests'),el('p','','Pick a test to see the lines it runs, or a line to see the tests that reach it.'),...D.cases.map(item));side.scrollTop=0}
function line(n){clear();picked=rows[n-1];picked.classList.add('picked');const hits=by.get(n)||[];
 side.replaceChildren(back(),el('h2','','Line '+n));
 (D.notes[n]||[]).forEach(t=>{const a=t.startsWith('! ');side.append(el('div','note'+(a?' alert':''),a?t.slice(2):t))});
 side.append(el('p','',hits.length?(hits.length===1?'One test runs it.':hits.length+' tests run it.'):missed.has(n)?'No test runs it. Either no input leads here, or the search did not find it.':'No statement of its own is counted here.'),...hits.map(item));side.scrollTop=0}
function part(title,groups){side.append(el('h3','',title));for(const [head,cells] of groups){side.append(el('div','head',head));if(!cells.length)continue;
 const make=r=>{const t=el('table');r.forEach(([k,v,m])=>{const tr=el('tr',m?'m':'');if(k)tr.append(el('td','',k));tr.append(el('td','',v||' '));t.append(tr)});return t};
 const strong=cells.filter(c=>c[2]||!c[0]),rest=cells.filter(c=>!c[2]&&c[0]);if(strong.length)side.append(make(strong));
 if(rest.length){const d=el('details');d.append(el('summary','',rest.length+(strong.length?' other fields':' fields')),make(rest));side.append(d)}}}
function show(c){clear();c.set.forEach(n=>rows[n-1]&&rows[n-1].classList.add('on'));side.replaceChildren(back(),el('h2','',c.name),el('p','',c.reason));part('Given',c.given);part('Then',c.then);side.scrollTop=0;
 const m=/^line (\d+)/.exec(c.reason);if(m&&rows[m[1]-1])rows[m[1]-1].scrollIntoView({block:'center',behavior:matchMedia('(prefers-reduced-motion:reduce)').matches?'auto':'smooth'})}
home();
</script></body></html>
"""
