"""Regression — German requests never surfaced domain tools.

All three tool-selection paths were English-only (plus some Polish web
patterns): the deterministic domain classifier (`_classify_agent_request`),
the `_KEYWORD_HINTS` force-include, and embedding retrieval (English tool
descriptions). A German request like "Erstelle einen Kalendereintrag für
morgen" matched nothing, so the agent got a toolset without the needed
tool and told the user it could not access it.

Both deterministic paths now carry German keywords across every domain;
these tests pin that. (test_tool_rag_german_calendar.py holds the original
calendar-only regression.)
"""

import pytest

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


@pytest.mark.parametrize("phrase,domain", [
    ("Zeig mir ungelesene E-Mails im Posteingang", "email"),
    ("Sende Chris die Zusammenfassung", "email"),
    ("Erstelle eine Notiz mit der Einkaufsliste", "notes_calendar_tasks"),
    ("Erinnere mich an den Zahnarzt", "notes_calendar_tasks"),
    ("Fass meinen Posteingang täglich zusammen", "notes_calendar_tasks"),
    ("Mach das jeden Morgen automatisch", "notes_calendar_tasks"),
    ("Schreibe einen Aufsatz über Goethe", "documents"),
    ("Bearbeite den zweiten Absatz im Brief", "documents"),
    ("Suche im Internet nach dem aktuellen Wetter", "web"),
    ("Was kostet die RTX 5090 gerade?", "web"),
    ("Recherchiere die Geschichte der Hanse", "web"),
    ("Öffne die Einstellungen", "ui"),
    ("Schalte die Websuche aus", "ui"),
    ("Benenne den Chat um", "sessions"),
    ("Lösche die Datei im Ordner backup", "files"),
    ("Beende den Job im Hintergrund", "files"),
    ("Ändere die Einstellungen der Suchmaschine", "settings"),
    ("Speichere die Telefonnummer von Alex im Adressbuch", "contacts"),
    ("Welche Integrationen sind verbunden?", "integrations"),
    ("Stoppe das Modell auf dem GPU-Server", "cookbook"),
])
def test_german_phrases_hit_domain(phrase, domain):
    assert domain in _domains(phrase), f"{phrase!r} → expected {domain}"


@pytest.mark.parametrize("phrase,tool", [
    ("zeig mir den posteingang", "list_emails"),
    ("erstelle eine notiz für den einkauf", "manage_notes"),
    ("verschiebe das ticket in die nächste spalte", "manage_tickets"),
    ("benenne den chat um", "manage_session"),
    ("fass den posteingang täglich zusammen", "manage_tasks"),
    ("speichere die telefonnummer von alex", "resolve_contact"),
    ("frag claude nach einer zweiten meinung", "chat_with_model"),
    ("wie ist das wetter morgen", "web_search"),
    ("recherchiere die geschichte der hanse", "trigger_research"),
    ("ändere meine suchmaschine auf duckduckgo", "manage_settings"),
    ("öffne meine recherche zu solarpanels", "manage_research"),
    ("bearbeite den absatz im dokument", "edit_document"),
    ("zeig mir meine dokumente", "manage_documents"),
    ("aktiviere den dunkelmodus", "ui_control"),
    ("was läuft gerade im cookbook", "list_served_models"),
    ("starte das modell auf dem server", "serve_model"),
    ("brich den download ab und zeig den ladefortschritt", "list_downloads"),
    ("finde ein modell für deutsche texte", "search_hf_models"),
    ("welche modelle habe ich auf der festplatte", "list_cached_models"),
    ("schalte die websuche aus", "ui_control"),
    ("schreib mir ein gedicht über den herbst", "create_document"),
    ("ist der job im hintergrund fertig", "manage_bg_jobs"),
])
def test_german_phrases_force_include_tool(phrase, tool):
    ti = _index_without_embeddings()
    assert tool in ti.get_tools_for_query(phrase), f"{phrase!r} → expected {tool}"


def test_german_schedule_structures_force_manage_tasks():
    ti = _index_without_embeddings()
    for phrase in [
        "mach das alle 2 stunden",
        "prüfe die mails jeden abend",
        "starte das backup um 7 uhr",
        "räum die downloads wöchentlich auf",
    ]:
        assert "manage_tasks" in ti.get_tools_for_query(phrase), phrase


def test_news_query_does_not_drag_email_tools():
    # German "nachrichten" (= news AND messages) is deliberately NOT an email
    # keyword — a news query must not force-include the email toolset (#1707).
    ti = _index_without_embeddings()
    tools = ti.get_tools_for_query("zeig mir die neuesten nachrichten aus berlin")
    assert "send_email" not in tools
    assert "web_search" in tools  # "neuesten" is a web hint


def test_english_phrases_unaffected():
    ti = _index_without_embeddings()
    assert "list_emails" in ti.get_tools_for_query("reply to the unread email in my inbox")
    assert "manage_notes" in ti.get_tools_for_query("add milk to my todo list")
    assert "notes_calendar_tasks" in _domains("remind me to buy milk")
    assert "cookbook" in _domains("what models are running")
