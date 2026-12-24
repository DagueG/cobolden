import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).parent


def pytest_collection_modifyitems(items):
    if shutil.which("cobc") is None:
        for item in items:
            if "needs_cobc" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="GnuCOBOL is not installed"))
