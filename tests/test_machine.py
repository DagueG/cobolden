"""Our machine and GnuCOBOL must do the same thing."""
from pathlib import Path

import pytest

from cobolden.cases import Case
from cobolden.explorer import Explorer
from cobolden.layout import GNU, IBM
from cobolden.parser import parse_file
from cobolden.runner import Runner, compare

HERE = Path(__file__).parent


@pytest.mark.needs_cobc
@pytest.mark.parametrize("dialect", [IBM, GNU], ids=["ibm", "gnu"])
@pytest.mark.parametrize("name", ["NUMBERS", "TEXTS", "FILES"])
def test_same_as_gnucobol(name, dialect, tmp_path):
    source = HERE / "programs" / f"{name}.cbl"
    programs = parse_file(source, [HERE / "copy"], "fixed")
    explorer = Explorer(programs, dialect)
    ours = explorer.run(Case())
    runner = Runner([source], programs, tmp_path, [HERE / "copy"], dialect, explorer.shapes)
    runner.build()
    theirs = runner.run(Case())
    assert compare(ours, theirs, {}) == []
    assert len(theirs.stdout) > 2
