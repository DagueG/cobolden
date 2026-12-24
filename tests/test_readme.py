"""The console output in the README is what the tool prints."""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


@pytest.mark.needs_cobc
@pytest.mark.skipif(shutil.which("java") is None, reason="no Java")
def test_verify_output():
    text = (ROOT / "README.md").read_text()
    start = text.index("$ cobolden verify")
    shown = text[start : text.index("```", start)].split("\n", 1)[1]
    done = subprocess.run(
        [sys.executable, "-m", "cobolden.cli", "verify", "LATEFEE.tests.json", "--timeout", "60", "java", "LateFee.java"],
        cwd=ROOT / "examples" / "loan", env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"}, capture_output=True, text=True)
    assert done.stdout == shown


@pytest.mark.needs_cobc
def test_diff_output():
    text = (ROOT / "README.md").read_text()
    start = text.index("$ cobolden diff examples")
    shown = text[start : text.index("```", start)].split("\n", 1)[1]
    done = subprocess.run(
        [sys.executable, "-m", "cobolden.cli", "diff", "examples/loan/LATEFEE.cbl", "examples/loan/waiver/LATEFEE.cbl"],
        cwd=ROOT, env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"}, capture_output=True, text=True)
    days = re.compile(r"(?<=PM-DAYS-LATE = )\d+")  # any value above the limit will do, and solvers do not all pick the same
    assert days.sub("N", done.stdout[: len(shown)]) == days.sub("N", shown)
