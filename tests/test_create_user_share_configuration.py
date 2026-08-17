"""Admin "Add User" can hand the new account the creator's AI config.

POST /api/auth/users accepts `shareConfiguration`. When true the new user gets
copies of the creating admin's ModelEndpoint / ProviderAuthSession rows plus
their default model settings; when false (or absent, e.g. an older client) the
user is created exactly as before. A failing share must leave no user behind,
and the response must never carry API keys.
"""

import asyncio
import types
import uuid

import pytest

from routes.auth_routes import setup_auth_routes, CreateUserRequest


def _handler(router):
    for route in router.routes:
        if getattr(route, "path", "") == "/api/auth/users" and "POST" in getattr(route, "methods", set()):
            return route.endpoint
    raise AssertionError("POST /api/auth/users handler not found")


def _fake_request():
    app = types.SimpleNamespace(state=types.SimpleNamespace())
    return types.SimpleNamespace(cookies={"_dummy": "x"}, app=app)


def _auth_manager(created, deleted):
    def _create_user(username, password, is_admin):
        created.append((username, password, is_admin))
        return True

    def _delete_user(username, requesting_user):
        deleted.append(username)
        return True

    return types.SimpleNamespace(
        get_username_for_token=lambda token: "admin",
        is_admin=lambda user: True,
        create_user=_create_user,
        delete_user=_delete_user,
    )


def _call(body, monkeypatch, share_impl=None):
    created, deleted, shared = [], [], []
    router = setup_auth_routes(_auth_manager(created, deleted))

    import src.config_sharing as config_sharing

    def _default_share(source_user, target_user):
        shared.append((source_user, target_user))
        return {"endpoints": 2, "credentials": 1, "defaults": 3}

    monkeypatch.setattr(config_sharing, "share_configuration", share_impl or _default_share)
    result = asyncio.run(_handler(router)(body, _fake_request()))
    return result, created, deleted, shared


def test_share_flag_absent_behaves_like_false(monkeypatch):
    """An older client omitting the field must not error and must not share."""
    body = CreateUserRequest(username="bob", password="hunter2hunter2")
    assert body.shareConfiguration is False
    result, created, deleted, shared = _call(body, monkeypatch)
    assert result == {"ok": True}
    assert created and shared == [] and deleted == []


def test_share_false_does_not_copy_configuration(monkeypatch):
    body = CreateUserRequest(username="bob", password="hunter2hunter2", shareConfiguration=False)
    result, created, deleted, shared = _call(body, monkeypatch)
    assert result == {"ok": True}
    assert shared == [] and deleted == []


def test_share_true_copies_callers_configuration(monkeypatch):
    body = CreateUserRequest(username="bob", password="hunter2hunter2", shareConfiguration=True)
    result, created, deleted, shared = _call(body, monkeypatch)
    assert shared == [("admin", "bob")], "must share the CALLER's configuration"
    assert result["ok"] is True and result["shared_configuration"] is True
    assert deleted == []
    # No secrets in the response envelope.
    assert not any(k in result for k in ("api_key", "apiKey", "access_token", "token"))


def test_failed_share_rolls_the_user_back(monkeypatch):
    from src.config_sharing import ConfigurationShareError
    from fastapi import HTTPException

    def _boom(source_user, target_user):
        raise ConfigurationShareError("Could not share the AI connections")

    body = CreateUserRequest(username="bob", password="hunter2hunter2", shareConfiguration=True)
    with pytest.raises(HTTPException) as exc:
        _call(body, monkeypatch, share_impl=_boom)
    assert exc.value.status_code == 500


def test_failed_share_deletes_the_created_user(monkeypatch):
    from src.config_sharing import ConfigurationShareError
    from fastapi import HTTPException

    created, deleted = [], []
    router = setup_auth_routes(_auth_manager(created, deleted))

    import src.config_sharing as config_sharing

    def _boom(source_user, target_user):
        raise ConfigurationShareError("Could not share the default settings")

    monkeypatch.setattr(config_sharing, "share_configuration", _boom)
    with pytest.raises(HTTPException):
        asyncio.run(_handler(router)(
            CreateUserRequest(username="bob", password="hunter2hunter2", shareConfiguration=True),
            _fake_request(),
        ))
    assert deleted == ["bob"], "no half-configured user may survive a failed share"


# ---------------------------------------------------------------------------
# share_configuration against a real SQLite DB + a real prefs file.
# ---------------------------------------------------------------------------

@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    """Bind core.database.SessionLocal to a throwaway SQLite file.

    conftest's in-memory default is not guaranteed here (core.database may
    already be imported), and these tests must never write to data/app.db.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import core.database as database

    engine = create_engine(f"sqlite:///{tmp_path / 'share_test.db'}",
                           connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    yield
    engine.dispose()


def _seeded_db():
    from core.database import SessionLocal, ModelEndpoint, ProviderAuthSession
    db = SessionLocal()
    auth_id = str(uuid.uuid4())[:8]
    ep_id = str(uuid.uuid4())[:8]
    try:
        db.add(ProviderAuthSession(id=auth_id, provider="claude-subscription", owner="admin",
                                   base_url="https://api.anthropic.com", access_token="sk-secret"))
        db.add(ModelEndpoint(id=ep_id, name="Owned", base_url="http://localhost:8002/v1",
                             api_key="sk-owner-secret", owner="admin", provider_auth_id=auth_id))
        db.add(ModelEndpoint(id=str(uuid.uuid4())[:8], name="Shared",
                             base_url="http://localhost:9000/v1", owner=None))
        db.commit()
    finally:
        db.close()
    return ep_id, auth_id


def test_share_configuration_copies_endpoints_and_defaults(isolated_db, tmp_path, monkeypatch):
    import routes.prefs_routes as prefs_routes
    from core.database import SessionLocal, ModelEndpoint, ProviderAuthSession
    from src.config_sharing import share_configuration

    ep_id, auth_id = _seeded_db()
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "user_prefs.json"))
    prefs_routes._save_for_user("admin", {"default_endpoint_id": ep_id, "default_model": "gpt-x"})

    counts = share_configuration("admin", "bob")
    assert counts["endpoints"] == 1, "owner-null shared rows must not be duplicated"
    assert counts["credentials"] == 1

    db = SessionLocal()
    try:
        copies = db.query(ModelEndpoint).filter(ModelEndpoint.owner == "bob").all()
        assert len(copies) == 1
        copy = copies[0]
        assert copy.id != ep_id and copy.name == "Owned"
        assert copy.api_key == "sk-owner-secret", "credentials must come along"
        assert copy.provider_auth_id != auth_id, "must point at the copied credential row"
        cred = db.query(ProviderAuthSession).filter(ProviderAuthSession.owner == "bob").one()
        assert cred.id == copy.provider_auth_id and cred.access_token == "sk-secret"
    finally:
        db.close()

    bob_prefs = prefs_routes._load_for_user("bob")
    assert bob_prefs["default_model"] == "gpt-x"
    assert bob_prefs["default_endpoint_id"] == copy.id, "defaults must point at bob's own copy"


def test_failed_defaults_copy_removes_copied_endpoints(isolated_db, tmp_path, monkeypatch):
    import routes.prefs_routes as prefs_routes
    from core.database import SessionLocal, ModelEndpoint, ProviderAuthSession
    from src.config_sharing import share_configuration, ConfigurationShareError

    _seeded_db()
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(tmp_path / "user_prefs.json"))

    def _boom(user, prefs):
        raise OSError("disk full")

    monkeypatch.setattr(prefs_routes, "_save_for_user", _boom)
    with pytest.raises(ConfigurationShareError):
        share_configuration("admin", "carol")

    db = SessionLocal()
    try:
        assert db.query(ModelEndpoint).filter(ModelEndpoint.owner == "carol").count() == 0
        assert db.query(ProviderAuthSession).filter(ProviderAuthSession.owner == "carol").count() == 0
    finally:
        db.close()
