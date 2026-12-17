"""The dashboard's markup and script must agree about element ids.

``app.js`` looks elements up by id when it loads and again as it draws. A lookup that
finds nothing does not fail where it is made; it fails on the line that uses the
result, or not at all, and the symptom is a chart that never appears. Nothing else
ties the two files together, so this test does: every id the script asks for exists
in the page, every section a navigator points at exists, and no id is claimed twice.

The project has no JavaScript test runner, so this is the one automated guard on the
interface's wiring; the rest of the interface is checked in a browser.
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC_DIRECTORY = (
    Path(__file__).resolve().parents[2]
    / "analysis"
    / "python"
    / "abm_analysis"
    / "web"
    / "static"
)


def _page_ids() -> list[str]:
    """Return every ``id="…"`` in the page, in document order and with repeats."""

    html = (STATIC_DIRECTORY / "index.html").read_text(encoding="utf-8")
    return re.findall(r'\bid="([^"]+)"', html)


def _script_text() -> str:
    return (STATIC_DIRECTORY / "app.js").read_text(encoding="utf-8")


def _ids_the_script_asks_for() -> set[str]:
    """Return the ids the script looks up by a literal string.

    That is ``getElementById('x')`` and the chart helpers that take an element id as
    their first argument. Ids built from a template string are out of reach of a
    pattern match and are not checked.
    """

    script = _script_text()
    looked_up = re.findall(r"getElementById\(\s*'([^']+)'\s*\)", script)
    charts = re.findall(r"\b(?:drawPlot|setTwin|clearTwin)\(\s*'([^']+)'", script)
    purged = re.findall(r"Plotly\.purge\(\s*'([^']+)'", script)
    return set(looked_up) | set(charts) | set(purged)


def _navigation_block() -> str:
    """Return the text of the ``SECTION_NAVIGATION`` table in the script."""

    script = _script_text()
    start = script.index("const SECTION_NAVIGATION = {")
    end = script.index("\n};", start)
    return script[start:end]


def test_every_element_the_script_looks_up_exists_in_the_page() -> None:
    missing = sorted(_ids_the_script_asks_for() - set(_page_ids()))

    assert not missing, f"app.js looks up ids that index.html does not have: {missing}"


def test_the_check_is_not_vacuous() -> None:
    """If the script's quoting style changed, the patterns would match nothing and pass."""

    assert len(_ids_the_script_asks_for()) > 50
    assert len(_page_ids()) > 50


def test_every_navigator_and_each_section_it_points_at_exists() -> None:
    block = _navigation_block()
    navigators = re.findall(r"nav:\s*'([^']+)'", block)
    sections = re.findall(r"\[\s*'[^']+'\s*,\s*'([^']+)'", block)
    page_ids = set(_page_ids())

    assert len(navigators) == 3, "expected a navigator each for the run, cohort and study pages"
    assert len(sections) >= 15
    assert not [name for name in navigators if name not in page_ids]
    assert not [name for name in sections if name not in page_ids]


def test_no_id_is_claimed_twice() -> None:
    ids = _page_ids()
    repeated = sorted({name for name in ids if ids.count(name) > 1})

    assert not repeated, f"index.html repeats ids: {repeated}"
