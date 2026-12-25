"""Two versions of a program: is the difference found, and said truthfully?"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cobolden.bms import copybook
from cobolden.diff import NotComparable, diff
from cobolden.difftext import markdown, text, to_json
from cobolden.history import as_of, since
from cobolden.suite import Project

LOAN = Path(__file__).parents[1] / "examples" / "loan" / "LATEFEE.cbl"
RULE = "           IF {} \n               MOVE 0 TO WS-FEE\n           END-IF\n"
BEFORE_NOTICE = "           IF WS-FEE > 0\n"


def compare(tmp_path: Path, *edits: tuple[str, str], base: str = "", seconds: float = 40):
    original = base or LOAN.read_text()
    changed = original
    for a, b in edits:
        assert a in changed
        changed = changed.replace(a, b, 1)
    for name, source in (("old", original), ("new", changed)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "LATEFEE.cbl").write_text(source)
    return diff(*(Project(tmp_path / x / "LATEFEE.cbl", [], []).load() for x in ("old", "new")), tmp_path / "work", seconds)


@pytest.mark.parametrize("condition", [
    "PM-DAYS-LATE > 365", "PM-AMOUNT = 1234.56", "PM-AMOUNT > 50000 AND LN-PREFERRED", "WS-REFUSED > 2", "WS-READ > 20",
    "WS-REFUSED = 7 AND LN-PREFERRED", "LN-LATE-COUNT = 40 AND PM-BY-TRANSFER"])
def test_added_rule_is_shown(tmp_path: Path, condition: str) -> None:
    result = compare(tmp_path, (BEFORE_NOTICE, RULE.format(condition) + BEFORE_NOTICE))
    assert result.status == "differs"
    assert all(f.confirmed and not f.cut for f in result.findings)


def test_running_total(tmp_path: Path) -> None:
    base = LOAN.read_text().replace("       01  WS-RATE ", "       01  WS-TOTAL                 PIC S9(9)V99 COMP-3 VALUE 0.\n       01  WS-RATE ").replace(
        BEFORE_NOTICE, "           ADD WS-FEE TO WS-TOTAL\n" + BEFORE_NOTICE)
    result = compare(tmp_path, (BEFORE_NOTICE, RULE.format("WS-TOTAL > 25000") + BEFORE_NOTICE), base=base)
    assert result.status == "differs" and result.findings[0].confirmed


def test_limits_are_exact(tmp_path: Path) -> None:
    result = compare(tmp_path, (BEFORE_NOTICE, RULE.format("PM-DAYS-LATE > 365") + BEFORE_NOTICE))
    rows = {name: note for _, fields in result.findings[0].given for name, _, note in fields}
    assert rows["PM-DAYS-LATE"] == "366 or more"
    shown = text(result)
    assert "NOTICES: before 1 record, after 0" in shown and "Confirmed" in shown
    assert "| NOTICES | 1 record | 0 |" in markdown(result)
    assert to_json(result)["changes"][0]["confirmed"]


def test_layout_is_not_a_change(tmp_path: Path) -> None:
    result = compare(tmp_path, ("           PERFORM READ-PAYMENT\n", "      * read\n           PERFORM\n              READ-PAYMENT\n"))
    assert result.status == "same"


def test_same_meaning(tmp_path: Path) -> None:
    result = compare(tmp_path, ("IF PM-AMOUNT NOT > 0", "IF PM-AMOUNT <= 0"))
    assert result.status == "none"
    assert "not a proof" in text(result)


def test_never_true_is_not_settled(tmp_path: Path) -> None:
    result = compare(tmp_path, ("       01  WS-RATE ", "       01  WS-SPARE                 PIC X(4).\n       01  WS-RATE "),
                     (BEFORE_NOTICE, RULE.format("WS-SPARE = 'ZZZZ'") + BEFORE_NOTICE), seconds=15)
    assert result.status == "unsettled"
    assert "WS-SPARE = 'ZZZZ' was never true" in text(result)
    assert len(result.units) == 1  # the new field and the statement that uses it go together


def test_each_change_has_its_own_example(tmp_path: Path) -> None:
    result = compare(tmp_path, ("DISPLAY 'READ    '", "DISPLAY 'RECORDS '"), ("PM-DAYS-LATE <= 90", "PM-DAYS-LATE < 90"),
                     ("IF PM-AMOUNT NOT > 0", "IF PM-AMOUNT <= 0"))
    assert len(result.changes) == 3 and len(result.findings) == 2
    assert any("RECORDS" in t for f in result.findings for t in f.texts)
    assert any(name == "PM-DAYS-LATE" and value == "90" for f in result.findings for _, rows in f.given for name, value, _ in rows)


def test_changes_that_cancel_out(tmp_path: Path) -> None:
    result = compare(tmp_path, ("ADD 1 TO WS-REFUSED", "ADD 2 TO WS-REFUSED"), ("DISPLAY 'REFUSED ' WS-REFUSED", "DIVIDE 2 INTO WS-REFUSED\n           DISPLAY 'REFUSED ' WS-REFUSED"),
                     seconds=20)
    assert result.status != "differs"


def test_other_record_length(tmp_path: Path) -> None:
    with pytest.raises(NotComparable, match="15 to 17 bytes"):
        compare(tmp_path, ("PM-LOAN-ID           PIC X(6)", "PM-LOAN-ID           PIC X(8)"))


def test_git(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=x", "-c", "user.email=x@x", *args], check=True, capture_output=True)

    (tmp_path / "src").mkdir()
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / "RATES.cpy").write_text("       01  RATE PIC 9 VALUE 1.\n")
    for name, body in (("USES", "       COPY RATES.\n       PROCEDURE DIVISION.\n           DISPLAY RATE.\n"), ("OTHER", "       PROCEDURE DIVISION.\n           DISPLAY 1.\n")):
        (tmp_path / "src" / f"{name}.cbl").write_text(f"       IDENTIFICATION DIVISION.\n       PROGRAM-ID. {name}.\n       DATA DIVISION.\n       WORKING-STORAGE SECTION.\n{body}")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "one")
    (tmp_path / "copy" / "RATES.cpy").write_text("       01  RATE PIC 9 VALUE 2.\n")
    assert [p.name for p in since(tmp_path, "HEAD").programs] == ["USES.cbl"]
    new = Project(tmp_path / "src" / "USES.cbl", [tmp_path / "copy"], [])
    result = diff(as_of(new, "HEAD", tmp_path / "before").load(), new.load(), tmp_path / "work", 5)
    assert result.status == "differs" and "of RATES" in text(result)


def test_screen_map() -> None:
    source = """MENU     DFHMSD TYPE=&SYSPARM,MODE=INOUT,LANG=COBOL,TIOAPFX=YES,%sX
               DSATTS=(COLOR,HILIGHT)
MENU1    DFHMDI SIZE=(24,80)
         DFHMDF POS=(1,1),LENGTH=6,INITIAL='Tran :'
OPTION   DFHMDF POS=(20,41),LENGTH=2,ATTRB=(FSET,IC)
         DFHMSD TYPE=FINAL
""" % (" " * (71 - len("MENU     DFHMSD TYPE=&SYSPARM,MODE=INOUT,LANG=COBOL,TIOAPFX=YES,")))
    got = " ".join(copybook(source).split())
    assert "01 MENU1I. 02 FILLER PIC X(12). 02 OPTIONL COMP PIC S9(4)." in got
    assert "FILLER PICTURE X(2). 02 OPTIONI PIC X(2). 01 MENU1O REDEFINES MENU1I." in got
    assert "02 OPTIONC PICTURE X. 02 OPTIONH PICTURE X. 02 OPTIONO PIC X(2)." in got


BREAK = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. BREAKS.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT CARDS ASSIGN TO CARDS.
       DATA DIVISION.
       FILE SECTION.
       FD CARDS.
       01 CARD.
          05 C-DEPT   PIC X(4).
          05 C-HOURS  PIC S9(3)V9 COMP-3.
       WORKING-STORAGE SECTION.
       77 AT-END      PIC X VALUE 'N'.
       77 LAST-DEPT   PIC X(4) VALUE LOW-VALUES.
       77 TOTAL       PIC S9(5)V9 COMP-3 VALUE 0.
       77 EXTRA       PIC S9(3)V9 COMP-3 VALUE 0.
       77 SHOWN       PIC ----9.9.
       PROCEDURE DIVISION.
           OPEN INPUT CARDS.
       NEXT-CARD.
           READ CARDS AT END GO TO THE-END.
           IF C-DEPT NOT = LAST-DEPT
               PERFORM TOTALS
               MOVE C-DEPT TO LAST-DEPT
               MOVE 0 TO TOTAL
           END-IF.
           IF C-HOURS > 40
               COMPUTE EXTRA = C-HOURS - 40
               ADD EXTRA TO TOTAL
           END-IF.
           ADD C-HOURS TO TOTAL.
           GO TO NEXT-CARD.
       THE-END.
           PERFORM TOTALS.
           CLOSE CARDS.
           STOP RUN.
       TOTALS.
           MOVE TOTAL TO SHOWN.
           DISPLAY LAST-DEPT SHOWN.
"""


def test_total_that_is_not_reset_needs_two_groups(tmp_path: Path) -> None:
    result = compare(tmp_path, ("MOVE 0 TO TOTAL", "CONTINUE"), base=BREAK)
    assert result.status == "differs" and all(f.confirmed for f in result.findings)
    assert "as in record" in text(result)


def test_wider_packed_field_is_no_difference(tmp_path: Path) -> None:
    result = compare(tmp_path, ("77 EXTRA       PIC S9(3)V9", "77 EXTRA       PIC S9(5)V9"), base=BREAK)
    assert result.status == "none"


def test_new_names_are_no_change(tmp_path: Path) -> None:
    result = compare(tmp_path, *[("EXTRA", "OVERTIME")] * 3, base=BREAK)
    assert result.status == "same" and "EXTRA is now OVERTIME" in text(result)


def test_name_that_is_lost_is_refused(tmp_path: Path) -> None:
    with pytest.raises(NotComparable, match="LAST-DEPTH is not defined"):
        compare(tmp_path, ("MOVE C-DEPT TO LAST-DEPT", "MOVE C-DEPT TO LAST-DEPTH"), base=BREAK)


def test_limit_that_only_shows_with_eight_records(tmp_path: Path) -> None:
    table = BREAK.replace("           IF C-HOURS > 40", "           ADD 1 TO CARDS-READ.\n           IF CARDS-READ > 8\n               DISPLAY 'FULL'\n               STOP RUN.\n           IF C-HOURS > 40").replace(
        "       PROCEDURE DIVISION.", "       77 CARDS-READ  PIC 9(4) VALUE 0.\n       PROCEDURE DIVISION.")
    result = compare(tmp_path, ("CARDS-READ > 8", "CARDS-READ > 7"), base=table)
    assert result.status == "differs" and all(f.confirmed for f in result.findings)


ASKS = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. ASKS.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
           EXEC SQL INCLUDE SQLCA END-EXEC.
           EXEC SQL DECLARE C1 CURSOR FOR
               SELECT AMOUNT FROM CLAIM WHERE STATUS = 'O'
           END-EXEC.
       01 WS-ID      PIC 9(6).
       01 WS-PAID    PIC S9(7)V99 COMP-3.
       PROCEDURE DIVISION.
           ACCEPT WS-ID.
           EXEC SQL OPEN C1 END-EXEC.
           EXEC SQL FETCH C1 INTO :WS-PAID END-EXEC.
           IF SQLCODE = 0
               EXEC SQL UPDATE CLAIM SET AMOUNT = AMOUNT - :WS-PAID
                   WHERE ID = :WS-ID END-EXEC
           END-IF.
           GOBACK.
"""


@pytest.mark.parametrize(("old", "new"), [("AMOUNT - :WS-PAID", "AMOUNT + :WS-PAID"), ("STATUS = 'O'", "STATUS <> 'O'")])
def test_changed_query_is_never_harmless(tmp_path: Path, old: str, new: str) -> None:
    result = compare(tmp_path, (old, new), base=ASKS, seconds=10)
    assert result.status == "differs" and not result.findings[0].confirmed
    assert "statement: before" in result.findings[0].texts[0]


def test_query_laid_out_differently_is_no_change(tmp_path: Path) -> None:
    result = compare(tmp_path, ("                   WHERE ID", "                 WHERE  ID"), base=ASKS, seconds=10)
    assert result.status == "same"


def test_branch_is_compared_with_where_it_started(tmp_path: Path) -> None:
    def run(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=T", "-c", "user.email=t@example.com", *args], check=True, capture_output=True)

    (tmp_path / "a").mkdir()
    for name in ("KEPT", "MOVED", "GONE"):
        (tmp_path / "a" / f"{name}.cbl").write_text(LOAN.read_text().replace("LATEFEE", name))
    run("init", "-q", "-b", "main"), run("add", "-A"), run("commit", "-qm", "one"), run("checkout", "-qb", "mine")
    run("mv", "a/MOVED.cbl", "a/THERE.cbl"), run("rm", "-q", "a/GONE.cbl")
    text_ = (tmp_path / "a" / "THERE.cbl").read_text()
    (tmp_path / "a" / "THERE.cbl").write_text(text_.replace("PM-DAYS-LATE <= 90", "PM-DAYS-LATE <= 91"))
    (tmp_path / "a" / "FRESH.cbl").write_text(BREAK)
    run("add", "-A"), run("commit", "-qm", "two"), run("checkout", "-q", "main")
    (tmp_path / "a" / "KEPT.cbl").write_text(LOAN.read_text().replace("LATEFEE", "KEPT").replace("<= 90", "<= 60"))
    run("commit", "-qam", "somebody else"), run("checkout", "-q", "mine")
    past = since(tmp_path, "main")
    assert [p.name for p in past.programs] == ["THERE.cbl"]
    assert [p.name for p in past.moved.values()] == ["MOVED.cbl"]
    assert ([p.name for p in past.added], [p.name for p in past.deleted]) == (["FRESH.cbl"], ["GONE.cbl"])
    there = past.programs[0]
    old = as_of(Project(there, [], []), past.start, tmp_path / "before", past.moved[there]).load()
    assert old.source.name == "MOVED.cbl"


PRINT = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. LETTER
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT F ASSIGN TO "/tmp/cobolden-never-written.txt"
               ORGANIZATION IS {}.
       DATA DIVISION.
       FILE SECTION.
       FD F.
       01 R PIC X(20).
       WORKING-STORAGE SECTION.
       01 WS-TRACE PIC X VALUE "N".
       01 WS-ANSWER PIC X(8).
       PROCEDURE DIVISION.
           OPEN OUTPUT F.
           WRITE R FROM "Dear customer" AFTER ADVANCING PAGE.
           WRITE R FROM "You owe us" AFTER ADVANCING 2 LINES.
           IF WS-TRACE EQUALS "Y"
               DISPLAY "traced"
           END-IF.
           CALL "SYSTEM" USING WS-ANSWER.
           CLOSE F.
           STOP RUN.
       NEVER-USED.
           DISPLAY "old".
"""


@pytest.mark.parametrize("organization", ["SEQUENTIAL", "LINE SEQUENTIAL"])
def test_printed_page(tmp_path: Path, organization: str) -> None:
    result = compare(tmp_path, ("ADVANCING 2", "ADVANCING 3"), base=PRINT.format(organization), seconds=5)
    shown = text(result)
    assert "line 3: before no such line, after a blank line" in shown or "line 4: before no such line, after a blank line" in shown
    assert result.findings[0].confirmed  # neither the file nor the call touched this computer
    assert not Path("/tmp/cobolden-never-written.txt").exists()


@pytest.mark.parametrize("edit", [('"old"', '"new"'), ('"traced"', '"followed"')])
def test_nothing_leads_there(tmp_path: Path, edit: tuple[str, str]) -> None:
    result = compare(tmp_path, edit, base=PRINT.format("SEQUENTIAL"), seconds=5)
    assert result.status == "none" and "No path of the program leads there." in text(result)


CURSOR = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. LIST.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
           EXEC SQL INCLUDE SQLCA END-EXEC.
       01 WS-TYPED PIC X(10).
       01 WS-LIMIT PIC 9(4).
       01 WS-AMOUNT PIC 9(4).
       PROCEDURE DIVISION.
           ACCEPT WS-TYPED.
           MOVE FUNCTION NUMVAL(WS-TYPED) TO WS-LIMIT.
           EXEC SQL DECLARE C CURSOR FOR SELECT AMOUNT FROM T END-EXEC.
           EXEC SQL OPEN C END-EXEC.
           IF SQLSTATE NOT = ZERO
               DISPLAY "no table" STOP RUN
           END-IF.
           EXEC SQL FETCH C INTO :WS-AMOUNT END-EXEC.
           PERFORM UNTIL SQLSTATE NOT = ZERO
               IF WS-AMOUNT > WS-LIMIT
                   DISPLAY WS-AMOUNT
               END-IF
               EXEC SQL FETCH C INTO :WS-AMOUNT END-EXEC
           END-PERFORM.
           IF SQLSTATE NOT = "02000"
               DISPLAY "lost"
           END-IF.
           IF WS-LIMIT > 120
               DISPLAY "high limit"
           END-IF.
           STOP RUN.
"""


@pytest.mark.parametrize("edit", [('"no table"', '"no such table"'), ('"lost"', '"gone"'), ("> 120", "> 130")])
def test_database_answers(tmp_path: Path, edit: tuple[str, str]) -> None:
    result = compare(tmp_path, edit, base=CURSOR, seconds=10)
    assert result.status == "differs" and result.findings[0].confirmed


def test_code_of_a_called_program(tmp_path: Path) -> None:
    """Jumps are followed in every program of the source."""
    base = PRINT.format("SEQUENTIAL") + "       END PROGRAM LETTER.\n" + PRINT.format("SEQUENTIAL").replace("LETTER", "SECOND") + "       END PROGRAM SECOND.\n"
    result = compare(tmp_path, ('"old"', '"new"'), base=base, seconds=5)
    assert "No path of the program leads there." in text(result)
