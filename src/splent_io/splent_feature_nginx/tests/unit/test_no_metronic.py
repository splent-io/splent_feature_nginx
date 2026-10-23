"""No Metronic in the feature's own templates, scripts and Python.

uvlhub's shell is AdminKit on Bootstrap 5.2, and Metronic, a commercial
theme whose licence does not allow redistributing it, is gone from the
product. What a feature wrote against it does nothing without it: an icon
draws blank, a button loses its look, a script calls a global nobody
defines. This keeps it from coming back in the templates, the scripts and
the markup Python builds. Vendored libraries and compiled bundles are not
the feature's own code, and the tests may name what they guard against.
"""

import re
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2]

SKIPPED = {"tests", "vendor", "dist", "node_modules", "__pycache__", "migrations"}
SUFFIXES = {".html", ".js", ".css", ".py"}

PATTERNS = {
    "keenicons class": r"\bki-[a-z]",
    "data-kt- attribute": r"\bdata-kt-",
    "KT global": r"\bKT[A-Z]",
    "Metronic menu class": (
        r"\bmenu-(?:item|link|title|icon|sub|arrow|bullet|content|section"
        r"|accordion|rounded|column|state)\b"
    ),
    "Metronic class Bootstrap 5.2 lacks": (
        r"\b(?:btn-icon|btn-light-(?:primary|secondary|success|info|warning"
        r"|danger|dark)|btn-active-[\w-]+|svg-icon|fs-[7-9]|text-gray-\d00"
        r"|badge-light-[\w-]*|form-check-(?:sm|lg|solid|custom))\b"
    ),
}


def _own_files():
    for path in sorted(PACKAGE.rglob("*")):
        folders = set(path.relative_to(PACKAGE).parts[:-1])
        if path.is_file() and path.suffix in SUFFIXES and not folders & SKIPPED:
            yield path


def test_there_is_code_to_search():
    assert any(path.name == "__init__.py" for path in _own_files())


@pytest.mark.parametrize("pattern", PATTERNS.values(), ids=PATTERNS.keys())
def test_no_metronic(pattern):
    regex = re.compile(pattern)
    found = [
        f"{path.relative_to(PACKAGE)}:{number}: {line.strip()}"
        for path in _own_files()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if regex.search(line)
    ]

    assert not found, "\n".join(found)
