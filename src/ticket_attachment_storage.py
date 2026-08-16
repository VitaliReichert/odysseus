"""
ticket_attachment_storage.py

Save/load helper for image attachments on tickets (screenshots of UI bugs
etc - routes/ticket_routes.py). Mirrors the conventions of the project's
other upload code (src/upload_handler.py, src/secret_storage.py):

- files live under a single DATA_DIR-derived directory
  (src.constants.TICKET_ATTACHMENTS_DIR), created on first use, same as
  every other *_DIR in src/constants.py.
- the on-disk name is never the client-supplied name: it's a fresh UUID
  plus the extension implied by the (already-validated) MIME type, so a
  crafted filename can't collide with another attachment or escape the
  storage directory (see save_attachment_file / _resolve_stored_path).
- filenames are additionally sanitized with the shared secure_filename()
  from src.upload_handler, the same helper the generic upload pipeline
  uses, so filename handling stays consistent across the app.

MIME-type/size validation and the strict "only these allowed types, 5 MB
max" rule live in routes/ticket_routes.py (the route is what the ticket
spec actually calls out) - this module only owns the bytes-on-disk part.
"""

import os
import uuid
import logging

from src.constants import TICKET_ATTACHMENTS_DIR
from src.upload_handler import secure_filename
from src.upload_limits import TICKET_ATTACHMENT_ALLOWED_TYPES

logger = logging.getLogger(__name__)


def get_attachment_dir() -> str:
    """Return the ticket-attachments storage dir, creating it if missing."""
    os.makedirs(TICKET_ATTACHMENTS_DIR, exist_ok=True)
    return TICKET_ATTACHMENTS_DIR


def _resolve_stored_path(stored_name: str) -> str:
    """Resolve a stored file name to an absolute path inside the storage dir.

    Rejects anything that would escape TICKET_ATTACHMENTS_DIR (path
    separators, "..", absolute paths) - stored_name is always a value we
    generated in save_attachment_file, never a raw client-supplied path,
    but callers (e.g. the retrieval/delete routes) still go through this
    so a corrupted/tampered DB row can't be used to read/delete arbitrary
    files.
    """
    base = os.path.realpath(get_attachment_dir())
    candidate = os.path.realpath(os.path.join(base, stored_name))
    if os.path.commonpath([base, candidate]) != base:
        raise ValueError("stored_name escapes the attachment storage directory")
    return candidate


def save_attachment_file(content: bytes, original_filename: str, mime_type: str) -> str:
    """Persist attachment bytes to disk and return the generated stored file name.

    The stored name is a fresh UUID4 plus the extension matching mime_type
    (falls back to the sanitized original extension if the MIME type isn't
    in the allowlist - callers are expected to have already validated it).
    This can never collide with an existing file and never reuses any part
    of the client-supplied path, satisfying the "no raw client path as the
    storage path" rule.
    """
    exts = TICKET_ATTACHMENT_ALLOWED_TYPES.get(mime_type)
    if exts:
        ext = exts[0]
    else:
        _, ext = os.path.splitext(secure_filename(original_filename or ""))
        ext = ext or ""
    stored_name = f"{uuid.uuid4().hex}{ext}"
    path = _resolve_stored_path(stored_name)
    with open(path, "wb") as f:
        f.write(content)
    return stored_name


def load_attachment_file(stored_name: str) -> bytes:
    """Read back the bytes for a previously saved attachment."""
    path = _resolve_stored_path(stored_name)
    with open(path, "rb") as f:
        return f.read()


def delete_attachment_file(stored_name: str) -> None:
    """Remove a stored attachment file. Silently no-ops if already gone."""
    path = _resolve_stored_path(stored_name)
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
