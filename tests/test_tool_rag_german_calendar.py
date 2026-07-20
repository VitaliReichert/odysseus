"""Regression — German calendar requests never surfaced `manage_calendar`.

All three tool-selection paths were English-only for calendar intent:
the deterministic domain classifier (`_classify_agent_request`), the
`_KEYWORD_HINTS` force-include, and embedding retrieval (English tool
descriptions). A German request like "Erstelle einen Kalendereintrag für
morgen" matched nothing, so the agent got a toolset without any calendar
tool and told the user it could not access the calendar.

Both deterministic paths now carry German keywords; these tests pin that.
"""

from src.agent_loop import _classify_agent_request
from src.tool_index import ToolIndex


def _index_without_embeddings():
    """A ToolIndex whose retrieval returns nothing, so get_tools_for_query
    exercises only the deterministic base + keyword-hint logic."""
    ti = ToolIndex.__new__(ToolIndex)        # skip __init__ (no ChromaDB/fastembed)
    ti.retrieve = lambda query, k=8: []
    return ti


def _domains(text):
    return _classify_agent_request([{"role": "user", "content": text}], text)["domains"]


def test_german_calendar_phrases_hit_calendar_domain():
    for phrase in [
        "Erstelle einen Kalendereintrag für morgen 10 Uhr",
        "Trag den Termin bitte in den Kalender ein",
        "Welche Termine habe ich nächste Woche?",
        "Besprechung mit Alex am Freitag eintragen",
    ]:
        assert "notes_calendar_tasks" in _domains(phrase), phrase


def test_german_calendar_phrases_force_include_manage_calendar():
    ti = _index_without_embeddings()
    for phrase in [
        "erstelle einen kalendereintrag für morgen",
        "trag den termin in den kalender ein",
        "welche termine habe ich diese woche",
    ]:
        assert "manage_calendar" in ti.get_tools_for_query(phrase), phrase


def test_terminal_does_not_trigger_calendar():
    # "termin" is a calendar keyword but "terminal" must not match it.
    assert "notes_calendar_tasks" not in _domains("öffne ein terminal und zeig mir htop")
    ti = _index_without_embeddings()
    assert "manage_calendar" not in ti.get_tools_for_query("run htop in the terminal")


def test_english_calendar_phrases_still_work():
    assert "notes_calendar_tasks" in _domains("create a calendar event for tomorrow")
    ti = _index_without_embeddings()
    assert "manage_calendar" in ti.get_tools_for_query("add a meeting to my calendar")
