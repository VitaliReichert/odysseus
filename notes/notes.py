"""Minimal notes module.

Stores notes as JSON records in notes/notes.json, located next to this file.

Public API:
    add_note(title: str, content: str) -> dict
    list_notes() -> list
    delete_note(note_id: int) -> bool

CLI usage:
    python notes/notes.py add "<title>" "<content>"
    python notes/notes.py list
    python notes/notes.py delete <id>
"""

import json
import os
import sys
from datetime import datetime, timezone

NOTES_DIR = os.path.dirname(os.path.abspath(__file__))
NOTES_FILE = os.path.join(NOTES_DIR, "notes.json")


def _read_notes():
    if not os.path.exists(NOTES_FILE):
        return []
    with open(NOTES_FILE, "r", encoding="utf-8") as f:
        content = f.read().strip()
        if not content:
            return []
        return json.loads(content)


def _write_notes(notes):
    with open(NOTES_FILE, "w", encoding="utf-8") as f:
        json.dump(notes, f, ensure_ascii=False, indent=2)


def _validate_title(title):
    if title is None or str(title).strip() == "":
        raise ValueError("title must not be empty")


def add_note(title: str, content: str) -> dict:
    _validate_title(title)

    notes = _read_notes()
    next_id = max((note["id"] for note in notes), default=0) + 1

    record = {
        "id": next_id,
        "title": title,
        "content": content,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    notes.append(record)
    _write_notes(notes)

    return record


def list_notes() -> list:
    return _read_notes()


def delete_note(note_id: int) -> bool:
    note_id = int(note_id)

    notes = _read_notes()
    remaining = [note for note in notes if note["id"] != note_id]

    if len(remaining) == len(notes):
        return False

    _write_notes(remaining)
    return True


def _usage_and_exit():
    print("usage: notes.py [add <title> <content> | list | delete <id>]", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    args = sys.argv[1:]

    if len(args) == 3 and args[0] == "add":
        _, title, content = args
        try:
            record = add_note(title, content)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(record, ensure_ascii=False))
        sys.exit(0)
    elif len(args) == 1 and args[0] == "list":
        print(json.dumps(list_notes(), ensure_ascii=False))
        sys.exit(0)
    elif len(args) >= 1 and args[0] == "delete":
        if len(args) != 2:
            print("usage: notes.py delete <id>", file=sys.stderr)
            sys.exit(1)
        try:
            note_id = int(args[1])
        except ValueError:
            print("usage: notes.py delete <id>", file=sys.stderr)
            sys.exit(1)
        if delete_note(note_id):
            print(f"Deleted note {note_id}")
            sys.exit(0)
        else:
            print(f"No note with id {note_id}")
            sys.exit(1)
    else:
        _usage_and_exit()
