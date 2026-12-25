"""Generation, replay and verification of a translation, end to end."""
import contextlib
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

from cobolden.cli import _split, main
from cobolden.cobj import Translated
from cobolden.mcp_server import handle
from cobolden.migration import reading, verify
from cobolden.report import describe_case, write_report
from cobolden.runner import NotRun
from cobolden.suite import Project, check, gaps, generate, load, save

HERE = Path(__file__).parent
LOAN = HERE.parent / "examples" / "loan"
pytestmark = pytest.mark.needs_cobc


@pytest.fixture(scope="module")
def loan(tmp_path_factory):
    folder = tmp_path_factory.mktemp("loan")
    project = Project(LOAN / "LATEFEE.cbl", [], []).load()
    return project, generate(project, folder, seconds=40), folder


@pytest.fixture(scope="module")
def orders(tmp_path_factory):
    folder = tmp_path_factory.mktemp("orders")
    project = Project(HERE / "programs" / "ORDERS.cbl", [HERE / "copy"], []).load()
    return project, generate(project, folder, seconds=40), folder


def test_every_branch_of_the_loan_program(loan):
    _, suite, _ = loan
    c = suite["coverage"]
    assert (c["lines_hit"], c["branches_hit"]) == (c["lines"], c["branches"])
    assert suite["disagreements"] == []
    assert suite["mutants"]["caught"] / suite["mutants"]["total"] > 0.88


def test_replay_and_round_trip(loan, tmp_path):
    project, suite, _ = loan
    save(suite, tmp_path / "s.json")
    assert check(project, load(tmp_path / "s.json"), tmp_path / "w") == []


def test_changed_program_is_noticed(loan, tmp_path):
    _, suite, _ = loan
    text = (LOAN / "LATEFEE.cbl").read_text()
    for old, new in (("PM-DAYS-LATE <= 30", "PM-DAYS-LATE <  30"), ("WS-FEE ROUNDED", "WS-FEE"), ("ADD 1.50", "ADD 1.05")):
        assert old in text
        source = tmp_path / "LATEFEE.cbl"
        source.write_text(text.replace(old, new))
        assert check(Project(source, [], []).load(), suite, tmp_path / "w"), new


def test_python_translation_passes(loan, tmp_path):
    _, suite, _ = loan
    failures, skipped, ran = verify(suite, [sys.executable, str(LOAN / "late_fee.py")], tmp_path)
    assert failures == [] and ran > 10 and skipped >= 1


@pytest.mark.parametrize("old, new", [
    ("ROUND_HALF_UP)", "'ROUND_HALF_EVEN')"), ("ROUND_HALF_UP)", "'ROUND_DOWN')"), ("days <= 5 and", "days < 5 and"),
    ("days <= 30", "days < 30"), ("days <= 90", "days < 90"), ("min(count + 1, 99)", "(count + 1) % 100"),
    ("cut(cut(unpack(loan[7:13]) - amount, 9) + fee, 9)", "cut(unpack(loan[7:13]) - amount + fee, 9)"), ("amount <= 0", "amount < 0"), ("return 4 if refused else 0", "return 0")])
def test_wrong_translations_fail(tmp_path, old, new):
    suite = load(LOAN / "LATEFEE.tests.json")
    text = (LOAN / "late_fee.py").read_text()
    assert old in text
    wrong = tmp_path / "wrong.py"
    wrong.write_text(text.replace(old, new))
    failures, _, _ = verify(suite, [sys.executable, str(wrong)], tmp_path / "w")
    assert failures


@pytest.mark.skipif(shutil.which("java") is None, reason="no Java")
def test_java_translation_shows_its_three_mistakes(tmp_path):
    suite = load(LOAN / "LATEFEE.tests.json")
    failures, _, _ = verify(suite, ["java", str(LOAN / "LateFee.java")], tmp_path, timeout=60)
    assert len(failures) >= 3


def test_online_program(orders, tmp_path):
    project, suite, _ = orders
    c = suite["coverage"]
    assert c["branches_hit"] >= c["branches"] - 1
    assert suite["disagreements"] == []
    assert check(project, suite, tmp_path / "w") == []
    source = tmp_path / "ORDERS.cbl"
    source.write_text((HERE / "programs" / "ORDERS.cbl").read_text().replace("ALREADY SHIPPED", "ALREADY SENT"))
    failures = check(Project(source, [HERE / "copy"], []).load(), suite, tmp_path / "w2")
    assert any("MSGO" in text for f in failures for text in f.differences)


def test_report_and_text(orders, tmp_path):
    project, suite, _ = orders
    write_report(suite, project, tmp_path / "r.html")
    page = (tmp_path / "r.html").read_text()
    data = json.loads(re.search(r'<script id="data"[^>]*>(.*?)</script>', page, re.DOTALL).group(1))
    assert len(data["cases"]) == len(suite["cases"])
    texts = [describe_case(r, suite) for r in suite["cases"]]
    assert any("ALREADY SHIPPED" in t for t in texts)


def test_mcp(loan, tmp_path):
    _, suite, _ = loan
    path = tmp_path / "s.json"
    save(suite, path)
    listed = handle({"id": 1, "method": "tools/list"}, tmp_path)["result"]["tools"]
    assert {"generate_tests", "check_program", "verify_translation"} <= {t["name"] for t in listed}
    call = {"id": 2, "method": "tools/call", "params": {"name": "show_case", "arguments": {"suite": str(path), "case": "case-001"}}}
    assert "Given" in handle(call, tmp_path)["result"]["content"][0]["text"]
    call["params"]["arguments"]["case"] = "case-999"
    assert handle(call, tmp_path)["result"]["isError"]


TOUCHES = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. TOUCHES.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT F ASSIGN TO
           '{file}'
           ORGANIZATION LINE SEQUENTIAL.
       DATA DIVISION.
       FILE SECTION.
       FD F.
       01 R PIC X(10).
       WORKING-STORAGE SECTION.
       01 CMD PIC X(80) VALUE
           '{command}'.
       01 ROUTINE PIC X(8) VALUE 'SYSTEM'.
       PROCEDURE DIVISION.
           OPEN OUTPUT F.
           CLOSE F.
           {call}
           GOBACK.
"""


@pytest.mark.parametrize("call", ["CALL 'SYSTEM' USING CMD.", "CALL ROUTINE USING CMD.", ""])
def test_nothing_is_touched_outside_the_work_folder(tmp_path, call):
    folder = Path(tempfile.mkdtemp(prefix="c"))  # a name that fits on a line
    mark = folder / "mark"
    source = tmp_path / "TOUCHES.cbl"
    source.write_text(TOUCHES.format(file="out" if call else mark, command=f"touch {mark}", call=call))
    try:
        suite = generate(Project(source, [], []).load(), tmp_path / "w", seconds=5)
    except NotRun:
        assert "ROUTINE" in call  # only the run would tell what it calls
    else:
        assert suite["cases"] and "ROUTINE" not in call
    assert not mark.exists()


@pytest.mark.parametrize("how", ["MOVE '{}' TO CMD.", "STRING '/' '{1}' DELIMITED BY SIZE INTO CMD."])
def test_a_file_named_while_it_runs(tmp_path, how):
    folder = Path(tempfile.mkdtemp(prefix="c", dir="/tmp"))
    mark = folder / "mark"
    source = tmp_path / "TOUCHES.cbl"
    text = TOUCHES.format(file="out", command="", call="").replace("ASSIGN TO\n           'out'", "ASSIGN TO CMD")
    source.write_text(text.replace("           OPEN OUTPUT F.", f"           {how.format(mark, str(mark)[1:])}\n           OPEN OUTPUT F."))
    with contextlib.suppress(NotRun):
        generate(Project(source, [], []).load(), tmp_path / "w", seconds=5)
    assert not mark.exists()


def test_a_file_named_upwards_stays_in_the_work_folder(tmp_path):
    source = tmp_path / "in" / "TOUCHES.cbl"
    source.parent.mkdir()
    source.write_text(TOUCHES.format(file="../../../mark", command="", call=""))
    generate(Project(source, [], []).load(), tmp_path / "in" / "w", seconds=5)
    assert [p for p in tmp_path.rglob("mark") if "data" not in p.parts] == []


RATES = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. RATES.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT USES ASSIGN TO USES.
       DATA DIVISION.
       FILE SECTION.
       FD USES.
       01 USE-REC.
          05 U-CODE  PIC X.
          05 U-QTY   PIC 9(3).
          05 U-DAYS  PIC 9(3).
       WORKING-STORAGE SECTION.
       01 T-VALUES   PIC X(9) VALUE 'A10B20C30'.
       01 T REDEFINES T-VALUES.
          05 E OCCURS 3 TIMES INDEXED BY X.
             10 E-CODE PIC X.
             10 E-RATE PIC 99.
       77 AT-END     PIC X VALUE 'N'.
       77 A-DAY      PIC 9(5)V99.
       PROCEDURE DIVISION.
           OPEN INPUT USES.
           PERFORM UNTIL AT-END = 'Y'
               READ USES AT END MOVE 'Y' TO AT-END
               NOT AT END
                   SET X TO 1
                   SEARCH E
                       AT END DISPLAY 'UNKNOWN ' U-CODE
                       WHEN E-CODE (X) = U-CODE
                           COMPUTE A-DAY = U-QTY * E-RATE (X)
                           DIVIDE A-DAY BY U-DAYS GIVING A-DAY ROUNDED
                               ON SIZE ERROR MOVE 0 TO A-DAY
                           END-DIVIDE
                           DISPLAY U-CODE ' ' A-DAY
                   END-SEARCH
               END-READ
           END-PERFORM.
           CLOSE USES.
           GOBACK.
"""
RATES_PY = """import sys
data = open("USES", "rb").read()
for k in range(0, len(data), 7):
    code, qty, days = data[k:k + 1].decode(), int(data[k + 1:k + 4]), int(data[k + 4:k + 7])
    rate = {"A": 10, "B": 20, "C": 30}.get(code)
    if rate is None:
        print("UNKNOWN", code)
        continue
    cents = (2 * 100 * qty * rate + days) // (2 * days) if days else 0
    print(code, "%05d%02d" % divmod(cents % 10**7, 100))
"""


def test_every_entry_of_a_table_is_used(tmp_path):
    source = tmp_path / "RATES.cbl"
    source.write_text(RATES)
    suite = generate(Project(source, [], []).load(), tmp_path / "w", seconds=20)
    assert not [x for x in gaps(suite, 100) if " only with " in x or "never" in x]
    wrong = {"right": ("", ""), "last entry": ('"C": 30', '"C": 31'), "divisor": ("(2 * days)", "2"), "zero": ("if days else 0", ""),
             "unknown": (".get(code)", "[code]")}
    for name, (old, new) in wrong.items():
        script = tmp_path / f"{name.replace(' ', '_')}.py"
        script.write_text(RATES_PY.replace(old, new) if old else RATES_PY)
        failures, _, _ = verify(suite, [sys.executable, str(script)], tmp_path / "t")
        assert bool(failures) == (name != "right"), (name, failures[:1])


def test_options_after_the_suite_belong_to_the_command():
    assert _split(["verify", "--show", "2", "s.json", "java", "-cp", "x", "Main"]) == ["verify", "--show", "2", "s.json", "--", "java", "-cp", "x", "Main"]


def test_agent_is_told_what_is_wrong_before_any_work(tmp_path):
    def answer(name, arguments):
        got = handle({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, tmp_path)["result"]
        return got.get("isError", False), got["content"][0]["text"]

    program = str(LOAN / "LATEFEE.cbl")
    assert answer("generate_tests", {"program": program}) == (True, "suite is missing")
    assert "give old" in answer("compare_versions", {"program": program})[1]
    assert "no tool nothing" in answer("nothing", {})[1]
    failed, text = answer("verify_translation", {"suite": str(LOAN / "LATEFEE.tests.json"), "command": f"python3 {LOAN / 'late_fee.py'}"})
    assert not failed and text.startswith("23 of 23") or "tests give the recorded result" in text


def test_numbers_read_the_same_in_every_form():
    assert reading(b"TOTAL 01234-") == reading(b"TOTAL -012.34") == reading(b"TOTAL -0000001234") != reading(b"TOTAL 012.34")
    assert reading(b"ID A1 0") == reading(b"ID A1 000")


def test_command_or_cobj(capsys):
    suite = str(LOAN / "LATEFEE.tests.json")
    assert main(["verify", suite]) == 2
    assert main(["verify", suite, "--cobj", str(LOAN / "LATEFEE.cbl"), "java", "X"]) == 2
    assert capsys.readouterr().err.count("--cobj") == 2


JAVA = pytest.mark.skipif(shutil.which("cobj") is None, reason="needs opensource COBOL 4J")


@JAVA
def test_the_java_of_opensource_cobol_4j(tmp_path):
    """Indexed files go there and back, the clock is the one of the tests."""
    source = LOAN / "LATEFEE.cbl"
    suite = load(LOAN / "LATEFEE.tests.json")
    java = Translated(Project(source, [], []).load(), suite, tmp_path)
    failures, _, ran = verify(suite, [], tmp_path, 60, java)
    assert ran == 24
    assert {f.case for f in failures} <= {"case-006"}  # ON SIZE ERROR is not seen by releases before their #947
    changed = tmp_path / "LATEFEE.cbl"
    changed.write_text(source.read_text().replace("ADD 1.50", "ADD 1.05"))
    java = Translated(Project(changed, [], []).load(), suite, tmp_path / "changed")
    assert len(verify(suite, [], tmp_path / "changed", 60, java)[0]) > 1


@JAVA
def test_java_parameters_dates_and_subprograms(tmp_path):
    (tmp_path / "PARM.cbl").write_text("""       IDENTIFICATION DIVISION.
       PROGRAM-ID. PARM.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT OUT-FILE ASSIGN TO OUTFILE ORGANIZATION INDEXED
               ACCESS SEQUENTIAL RECORD KEY OUT-KEY.
       DATA DIVISION.
       FILE SECTION.
       FD OUT-FILE.
       01 OUT-REC.
          05 OUT-KEY PIC X(8).
          05 OUT-TIME PIC X(8).
       LINKAGE SECTION.
       01 P-CODE PIC X(3).
       PROCEDURE DIVISION USING P-CODE.
           OPEN OUTPUT OUT-FILE.
           ACCEPT OUT-KEY FROM DATE YYYYMMDD.
           ACCEPT OUT-TIME FROM TIME.
           WRITE OUT-REC.
           CLOSE OUT-FILE.
           IF P-CODE = 'ABC' DISPLAY 'YES' ELSE DISPLAY 'NO'.
           GOBACK.
""")
    project = Project(tmp_path / "PARM.cbl", [], []).load()
    suite = generate(project, tmp_path / "w", seconds=5, strong=False)
    save(suite, tmp_path / "s.json")
    suite = load(tmp_path / "s.json")
    failures, _, ran = verify(suite, [], tmp_path / "j", 60, Translated(project, suite, tmp_path / "j"))
    assert ran >= 2 and failures == []
