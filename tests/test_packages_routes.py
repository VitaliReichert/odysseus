# tests/test_packages_routes.py
"""Coverage for routes/packages_routes.py — the Brain -> Add -> Packages panel.

Native-GUI equivalent of ODYSSEUS_EXTRA_PIP_PACKAGES: install/list/remove
pip targets at runtime, plus a read-only view of everything installed.
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.packages_routes import setup_packages_routes
from services.packages import PackagesManager


@pytest.fixture
def manager(tmp_path):
    return PackagesManager(path=str(tmp_path / "packages.json"))


@pytest.fixture
def client(manager, monkeypatch):
    # require_admin() 403s unless auth is explicitly disabled or the request
    # carries admin session state neither of which this bare-router
    # TestClient sets up. Mirrors the pattern used by other route tests
    # (e.g. test_api_token_routes.py) for exercising admin-gated endpoints.
    monkeypatch.setenv("AUTH_ENABLED", "false")
    app = FastAPI()
    app.include_router(setup_packages_routes(manager))
    return TestClient(app)


def test_empty_registry(client):
    r = client.get("/api/packages")
    assert r.status_code == 200
    assert r.json() == {"packages": []}


def test_add_installs_and_persists(client, manager, monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    monkeypatch.setattr("services.packages.subprocess.run", fake_run)

    r = client.post("/api/packages/add", json={"target": "six"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["package"]["status"] == "installed"
    assert body["package"]["name"] == "six"
    assert calls, "pip install should have been invoked"
    assert "install" in calls[0]

    r2 = client.get("/api/packages")
    assert r2.status_code == 200
    pkgs = r2.json()["packages"]
    assert len(pkgs) == 1
    assert pkgs[0]["target"] == "six"
    assert pkgs[0]["status"] == "installed"

    # Persisted to disk too.
    on_disk = json.loads(open(manager.path).read())
    assert on_disk[0]["target"] == "six"


def test_add_records_failure_without_500(client, monkeypatch):
    def fake_run(cmd, **kwargs):
        class R:
            returncode = 1
            stdout = ""
            stderr = "ERROR: Could not find a version that satisfies the requirement nope\n"
        return R()

    monkeypatch.setattr("services.packages.subprocess.run", fake_run)

    r = client.post("/api/packages/add", json={"target": "totally-not-a-real-package-xyz"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["package"]["status"] == "failed"
    assert "Could not find a version" in body["package"]["error"]


def test_add_rejects_blank_target(client):
    r = client.post("/api/packages/add", json={"target": "   "})
    assert r.status_code == 400


def test_remove_unregisters_and_uninstalls(client, monkeypatch):
    monkeypatch.setattr(
        "services.packages.subprocess.run",
        lambda cmd, **kwargs: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    client.post("/api/packages/add", json={"target": "six"})
    r = client.delete("/api/packages/six")
    assert r.status_code == 200
    assert r.json() == {"ok": True}

    r2 = client.get("/api/packages")
    assert r2.json() == {"packages": []}


def test_remove_missing_is_404(client):
    r = client.delete("/api/packages/does-not-exist")
    assert r.status_code == 404


def test_installed_endpoint_lists_pip_environment(client, monkeypatch):
    monkeypatch.setattr(
        "services.packages.subprocess.run",
        lambda cmd, **kwargs: type("R", (), {
            "returncode": 0,
            "stdout": json.dumps([{"name": "fastapi", "version": "0.100.0"},
                                   {"name": "Zeta", "version": "1.0"}]),
            "stderr": "",
        })(),
    )
    r = client.get("/api/packages/installed")
    assert r.status_code == 200
    names = [p["name"] for p in r.json()["packages"]]
    # Sorted case-insensitively.
    assert names == ["fastapi", "Zeta"]


def test_re_add_same_target_updates_in_place(client, monkeypatch):
    monkeypatch.setattr(
        "services.packages.subprocess.run",
        lambda cmd, **kwargs: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(),
    )
    client.post("/api/packages/add", json={"target": "six"})
    client.post("/api/packages/add", json={"target": "six"})
    r = client.get("/api/packages")
    assert len(r.json()["packages"]) == 1
