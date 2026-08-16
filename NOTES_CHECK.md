# Notes-Check

## 1. Verfügbare Tools geprüft

Ich habe die mir zur Laufzeit verfügbaren Tools durchgesehen (bash, python,
read_file, grep, glob, ls, get_workspace, write_file, edit_file,
create_document, manage_documents). Kein Tool ist als Notiz-Tool benannt oder
beschrieben (kein Tool enthält "note" im Namen oder in der Beschreibung, das
Notizen in der App speichert). `create_document` / `manage_documents` legen
Dokumente in der Dokumenten-Bibliothek an, sind laut Vorgabe aber explizit
**kein** Notes-Tool.

**Ergebnis: Fall B — es existiert kein Notes-Tool.**

## 2. Suche nach vorhandener Notiz-Funktionalität im Workspace

Ausgeführt im Repository-Root (`/app/workspace/odysseus`):

```
ls
grep -ri "note" -l -r . 2>/dev/null | grep -v "\.git/"
```

Ergebnis: Der Workspace enthielt vor diesem Ticket nur ein leeres Verzeichnis
`graphify-out/`. Die Grep-Suche lieferte **keine Treffer**.

**Gefundene vorbestehende Notiz-Dateien: none.**

## 3. Umgesetzte Funktionalität (Fall B)

Neu angelegt: `notes/notes.py` (Modul + CLI) und `notes/notes.json`
(Datenspeicher, JSON-Liste von Notiz-Records).

API in `notes/notes.py`:
- `add_note(title: str, content: str) -> dict`
- `list_notes() -> list`

Beide validieren, dass `title` nicht leer/nur-Whitespace ist
(sonst `ValueError("title must not be empty")`).

### Befehle zum Reproduzieren

Notiz anlegen:

```
python notes/notes.py add "<title>" "<content>"
```

Alle Notizen anzeigen:

```
python notes/notes.py list
```

Ohne/falsche Argumente gibt das Skript
`usage: notes.py [add <title> <content> | list]` auf stderr aus und beendet
sich mit Exit-Code 1.

## 4. Testnotiz erstellt

Es wurde genau eine Testnotiz angelegt mit:

- Titel: `Testnotiz`
- Inhalt: `Diese Notiz wurde zum Testen der Notes-Funktionalität erstellt.`

Erzeugt mit:

```
python notes/notes.py add "Testnotiz" "Diese Notiz wurde zum Testen der Notes-Funktionalität erstellt."
```

Gespeichert in: `notes/notes.json` (Record mit `id: 1`).

Abrufbar mit:

```
python notes/notes.py list
```

Sowohl der Coder als auch der Reviewer können die Notiz mit diesem Befehl im
Workspace-Root abrufen.
