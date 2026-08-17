"""Share an owner's AI/provider configuration and defaults with another user.

Used by the admin "Add User" flow (`POST /api/auth/users` with
`shareConfiguration: true`): the newly created account gets its own copies of

  * every `ModelEndpoint` row owned by the creating admin (plus the
    `ProviderAuthSession` credential rows those endpoints point at), and
  * the creating admin's default model/endpoint settings (the per-user
    whitelist in `src.settings._PER_USER_KEYS`, falling back to the global
    values in settings.json — that is where an admin's defaults actually live,
    see `get_default_chat` in routes/model_routes.py).

Copying (rather than adding a share flag) matches the data model: ownership is
a plain `owner` column and every read path already filters on it via
`src.auth_helpers.owner_filter`, so a copied row is immediately visible and
usable for the new user with no changes to the read paths.

Secrets (`api_key`, OAuth tokens) are copied inside the DB layer only — the
caller gets back counts, never credential values.
"""

import logging
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Columns that must never be carried over verbatim when cloning a row.
_SKIP_COLUMNS = {"id", "owner", "provider_auth_id", "created_at", "updated_at"}

# Pref keys holding a bare endpoint id — remapped onto the copied endpoints.
_ENDPOINT_ID_KEYS = (
    "default_endpoint_id",
    "utility_endpoint_id",
    "research_endpoint_id",
)

# Pref keys holding a list of {"endpoint_id": ..., "model": ...} entries.
_FALLBACK_LIST_KEYS = (
    "default_model_fallbacks",
    "utility_model_fallbacks",
    "vision_model_fallbacks",
)


class ConfigurationShareError(RuntimeError):
    """Raised when the configuration could not be handed to the new user."""


def _clone_columns(row, model_cls) -> Dict[str, Any]:
    """Return a column->value dict for `row`, minus identity/ownership fields."""
    values = {}
    for column in model_cls.__table__.columns.keys():
        if column in _SKIP_COLUMNS:
            continue
        values[column] = getattr(row, column, None)
    return values


def _copy_provider_auth_sessions(db, ProviderAuthSession, source_user: str,
                                 target_user: str) -> Dict[str, str]:
    """Clone the source user's credential rows. Returns old id -> new id."""
    id_map: Dict[str, str] = {}
    rows = (
        db.query(ProviderAuthSession)
        .filter(ProviderAuthSession.owner == source_user)
        .all()
    )
    for row in rows:
        new_id = str(uuid.uuid4())[:8]
        db.add(ProviderAuthSession(id=new_id, owner=target_user,
                                   **_clone_columns(row, ProviderAuthSession)))
        id_map[row.id] = new_id
    return id_map


def _copy_model_endpoints(db, ModelEndpoint, source_user: str, target_user: str,
                          auth_id_map: Dict[str, str]) -> Dict[str, str]:
    """Clone the source user's endpoints. Returns old endpoint id -> new id.

    Endpoints with `owner IS NULL` are already shared with every user, so they
    are deliberately not duplicated.
    """
    id_map: Dict[str, str] = {}
    rows = db.query(ModelEndpoint).filter(ModelEndpoint.owner == source_user).all()
    for row in rows:
        new_id = str(uuid.uuid4())[:8]
        old_auth_id = getattr(row, "provider_auth_id", None)
        db.add(ModelEndpoint(
            id=new_id,
            owner=target_user,
            provider_auth_id=auth_id_map.get(old_auth_id, old_auth_id),
            **_clone_columns(row, ModelEndpoint),
        ))
        id_map[row.id] = new_id
    return id_map


def _resolve_source_defaults(source_user: str) -> Dict[str, Any]:
    """The defaults the source user effectively runs with.

    Per-user prefs win; anything unset falls back to the global settings values
    (an admin's own defaults are stored globally, not per user).
    """
    from src.settings import load_settings, _PER_USER_KEYS
    from routes.prefs_routes import _load_for_user

    settings = load_settings() or {}
    prefs = (_load_for_user(source_user) or {}) if source_user else {}

    resolved: Dict[str, Any] = {}
    for key in _PER_USER_KEYS:
        value = prefs.get(key)
        if value in (None, "", [], {}):
            value = settings.get(key)
        if value in (None, "", [], {}):
            continue
        resolved[key] = value
    return resolved


def _remap_endpoint_ids(defaults: Dict[str, Any], ep_id_map: Dict[str, str]) -> Dict[str, Any]:
    """Point copied defaults at the copied endpoints instead of the originals."""
    if not ep_id_map:
        return defaults
    remapped = dict(defaults)
    for key in _ENDPOINT_ID_KEYS:
        current = remapped.get(key)
        if isinstance(current, str) and current in ep_id_map:
            remapped[key] = ep_id_map[current]
    for key in _FALLBACK_LIST_KEYS:
        entries = remapped.get(key)
        if not isinstance(entries, list):
            continue
        new_entries: List[Any] = []
        for entry in entries:
            if isinstance(entry, dict) and entry.get("endpoint_id") in ep_id_map:
                entry = {**entry, "endpoint_id": ep_id_map[entry["endpoint_id"]]}
            new_entries.append(entry)
        remapped[key] = new_entries
    return remapped


def _delete_rows(model_cls, ids: List[str]) -> None:
    """Best-effort cleanup of rows created by a share that later failed."""
    if not ids:
        return
    from core.database import SessionLocal
    db = SessionLocal()
    try:
        db.query(model_cls).filter(model_cls.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Failed to roll back shared configuration rows")
    finally:
        db.close()


def share_configuration(source_user: Optional[str], target_user: str) -> Dict[str, int]:
    """Give `target_user` the AI connections and defaults of `source_user`.

    Returns counts only — never credential values. Raises
    `ConfigurationShareError` if anything failed; in that case no partially
    shared state is left behind (DB rows are rolled back / removed again).
    """
    target_user = (target_user or "").strip().lower()
    if not target_user:
        raise ConfigurationShareError("Missing target user for configuration sharing")
    source_user = (source_user or "").strip().lower()
    if not source_user:
        # Single-user / unauthenticated mode: nothing is owner-scoped.
        return {"endpoints": 0, "credentials": 0, "defaults": 0}

    from core.database import SessionLocal, ModelEndpoint, ProviderAuthSession

    db = SessionLocal()
    try:
        auth_id_map = _copy_provider_auth_sessions(db, ProviderAuthSession,
                                                   source_user, target_user)
        ep_id_map = _copy_model_endpoints(db, ModelEndpoint, source_user,
                                          target_user, auth_id_map)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("Sharing AI connections with '%s' failed", target_user)
        raise ConfigurationShareError("Could not share the AI connections") from exc
    finally:
        db.close()

    # Defaults go into the per-user prefs store, which is a separate file and
    # therefore outside the DB transaction: undo the copied rows if it fails.
    try:
        from routes.prefs_routes import _load_for_user, _save_for_user

        defaults = _remap_endpoint_ids(_resolve_source_defaults(source_user), ep_id_map)
        target_prefs = _load_for_user(target_user) or {}
        target_prefs.update(defaults)
        _save_for_user(target_user, target_prefs)
    except Exception as exc:
        _delete_rows(ModelEndpoint, list(ep_id_map.values()))
        _delete_rows(ProviderAuthSession, list(auth_id_map.values()))
        logger.exception("Sharing default settings with '%s' failed", target_user)
        raise ConfigurationShareError("Could not share the default settings") from exc

    return {
        "endpoints": len(ep_id_map),
        "credentials": len(auth_id_map),
        "defaults": len(defaults),
    }
