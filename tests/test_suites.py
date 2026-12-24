"""Generation, replay and verification of a translation, end to end."""
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

from cobolden.mcp_server import handle
from cobolden.migration import verify
from cobolden.report import describe_case, write_report
from cobolden.suite import Project, check, generate, load, save

HERE = Path(__file__).parent
LOAN = HERE.parent / "examples" / "loan"
pytestmark = pytest.mark.needs_cobc


@pytest.fixture(scope="module")
def loan(tmp_path_factory):
    folder = tmp_path_factory.mktemp("loan")
    project = Project(LOAN / "LATEFEE.cbl", [], []).load()
    return project, generate(project, folder, seconds=20), folder


@pytest.fixture(scope="module")
def orders(tmp_path_factory):
    folder = tmp_path_factory.mktemp("orders")
    project = Project(HERE / "programs" / "ORDERS.cbl", [HERE / "copy"], []).load()
    return project, generate(project, folder, seconds=20), folder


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
def test_wrong_translations_fail(loan, tmp_path, old, new):
    _, suite, _ = loan
    text = (LOAN / "late_fee.py").read_text()
    assert old in text
    wrong = tmp_path / "wrong.py"
    wrong.write_text(text.replace(old, new))
    failures, _, _ = verify(suite, [sys.executable, str(wrong)], tmp_path / "w")
    assert failures


@pytest.mark.skipif(shutil.which("java") is None, reason="no Java")
def test_java_translation_shows_its_three_mistakes(loan, tmp_path):
    _, suite, _ = loan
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
