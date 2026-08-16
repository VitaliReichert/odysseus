# tests/test_vscode_routes.py
"""Coverage for the browser-VS-Code integration (routes/vscode_routes.py).

The proxy is the security boundary in front of an IDE with an integrated
terminal, so the tests that matter here are:

  1. Admin gating on EVERY proxied request, not just the first document, and on
     the WebSocket — which never passes through AuthMiddleware at all.
  2. The path/header rewriting that makes sub-path hosting work: prefix
     stripping upstream, prefix restoration on redirects and cookies, and
     hop-by-hop headers not being relayed.
  3. Framing: the panel must be able to iframe the editor, and only the panel.
"""
import gzip

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.vscode_routes as vsr
from core.middleware import SecurityHeadersMiddleware


# --------------------------------------------------------------------------
# Fake upstream
# --------------------------------------------------------------------------

def _fake_code_server(handler):
    """Install a MockTransport-backed client as the proxy's upstream."""
    vsr._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    return vsr._client


def _resp(status=200, headers=None, body=b""):
    """An upstream response the proxy can actually stream.

    `httpx.Response(..., content=b"x")` eagerly reads its own stream, which then
    makes the proxy's aiter_raw() raise StreamConsumed — an artifact of building
    responses in-process that a real code-server never produces. Handing httpx an
    async iterator keeps the body unread until the proxy pulls it.
    """
    async def _chunks():
        yield body

    return httpx.Response(status, headers=headers or {}, content=_chunks())


@pytest.fixture(autouse=True)
def _reset_proxy_client():
    yield
    vsr._client = None


@pytest.fixture
def app(monkeypatch):
    """App with the vscode router, an always-ready upstream, and admin allowed."""
    monkeypatch.setattr(vsr.manager, "upstream", lambda: "http://upstream:8080")
    async def _ready(folder=""):
        return True, ""
    monkeypatch.setattr(vsr.manager, "ensure_running", _ready)
    monkeypatch.setattr(vsr, "require_admin", lambda request: None)

    application = FastAPI()
    application.add_middleware(SecurityHeadersMiddleware)
    application.include_router(vsr.setup_vscode_routes())
    return application


# --------------------------------------------------------------------------
# Proxying
# --------------------------------------------------------------------------

def test_prefix_is_stripped_upstream(app):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return _resp(body=b"workbench")

    _fake_code_server(handler)
    resp = TestClient(app).get("/vscode/stable-abc/static/out/vs/loader.js?v=1")

    assert resp.status_code == 200
    # code-server derives its asset base from the path it is served at, so it
    # must see the request WITHOUT /vscode — same as nginx `proxy_pass .../;`.
    assert seen["url"] == "http://upstream:8080/stable-abc/static/out/vs/loader.js?v=1"


def test_root_is_served_not_redirected_to_trailing_slash(app):
    """The regression that broke the panel behind Cloudflare.

    Redirecting /vscode -> /vscode/ is a loop wherever a fronting proxy
    normalises the trailing slash off: the target comes straight back as
    /vscode and the browser gives up with ERR_TOO_MANY_REDIRECTS. The document
    has to be served from the slashless URL too.
    """
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return _resp(200, {"content-type": "text/html"}, b"<html><head></head></html>")

    _fake_code_server(handler)
    resp = TestClient(app).get("/vscode?folder=/srv/code", follow_redirects=False)

    assert resp.status_code == 200
    assert seen["url"] == "http://upstream:8080/?folder=/srv/code"


def test_workbench_document_gets_a_base_tag(app):
    _fake_code_server(
        lambda request: _resp(
            200,
            {"content-type": "text/html; charset=utf-8"},
            b'<html><head>\n<link href="./_static/x.css">\n</head></html>',
        )
    )
    resp = TestClient(app).get("/vscode?folder=/srv/code")

    # <base> is what lets "./_static/x.css" resolve to /vscode/_static/x.css
    # from BOTH /vscode and /vscode/, so the trailing slash stops mattering.
    assert b'<head><base href="/vscode/">' in resp.content


def test_base_tag_is_not_injected_twice(app):
    _fake_code_server(
        lambda request: _resp(
            200, {"content-type": "text/html"}, b'<html><head><base href="/elsewhere/"></head></html>'
        )
    )
    resp = TestClient(app).get("/vscode/")

    assert resp.content.count(b"<base") == 1


def test_gzipped_html_is_decoded_before_injection(app):
    body = gzip.compress(b"<html><head></head><body>workbench</body></html>")
    _fake_code_server(
        lambda request: _resp(200, {"content-type": "text/html", "content-encoding": "gzip"}, body)
    )
    resp = TestClient(app).get("/vscode/")

    # The document is rewritten, so it can no longer claim to be gzipped —
    # content-encoding has to go with it or the browser decodes garbage.
    assert "content-encoding" not in {k.lower() for k in resp.headers}
    assert b'<base href="/vscode/">' in resp.content
    assert int(resp.headers["content-length"]) == len(resp.content)


def test_redirect_location_is_rewritten_back_under_prefix(app):
    _fake_code_server(lambda request: _resp(302, {"location": "/login?to=%2F"}))
    resp = TestClient(app).get("/vscode/anything", follow_redirects=False)

    assert resp.headers["location"] == "/vscode/login?to=%2F"


def test_relative_redirect_is_resolved_against_the_upstream_path(app):
    """code-server redirects its root relatively, e.g. "./?folder=/src".

    Passed through untouched that resolves against the BROWSER's URL, which is
    one directory too high whenever the document is at /vscode rather than
    /vscode/ — it would land on the Odysseus index instead of the editor.
    """
    _fake_code_server(lambda request: _resp(302, {"location": "./?folder=/srv/code"}))
    resp = TestClient(app).get("/vscode", follow_redirects=False)

    assert resp.headers["location"] == "/vscode/?folder=/srv/code"


def test_relative_redirect_from_a_subpath_keeps_its_directory(app):
    _fake_code_server(lambda request: _resp(302, {"location": "./login"}))
    resp = TestClient(app).get("/vscode/stable-abc/page", follow_redirects=False)

    assert resp.headers["location"] == "/vscode/stable-abc/login"


def test_absolute_redirect_is_rewritten_to_local_prefix(app):
    _fake_code_server(lambda request: _resp(302, {"location": "http://upstream:8080/manifest.json"}))
    resp = TestClient(app).get("/vscode/x", follow_redirects=False)

    # The upstream's own host must never leak into the browser: it isn't
    # reachable from there, and following it would leave the proxied origin.
    assert resp.headers["location"] == "/vscode/manifest.json"


def test_cookie_path_is_scoped_to_the_prefix(app):
    _fake_code_server(
        lambda request: _resp(200, {"set-cookie": "code-server-session=abc; Path=/; HttpOnly"})
    )
    resp = TestClient(app).get("/vscode/")

    assert "Path=/vscode/" in resp.headers["set-cookie"]


def test_hop_by_hop_headers_are_not_relayed(app):
    _fake_code_server(
        lambda request: _resp(200, {"connection": "keep-alive", "transfer-encoding": "chunked"}, b"x")
    )
    resp = TestClient(app).get("/vscode/")

    assert "transfer-encoding" not in {k.lower() for k in resp.headers}


def test_gzipped_body_is_relayed_undecoded(app):
    body = gzip.compress(b"var workbench = 1;" * 100)
    _fake_code_server(
        lambda request: _resp(200, {"content-encoding": "gzip"}, body)
    )
    resp = TestClient(app).get("/vscode/main.js")

    # aiter_raw() forwards the compressed bytes, so content-encoding stays
    # truthful and httpx/the browser decodes exactly once.
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.content.startswith(b"var workbench")


def test_upstream_origin_is_presented_to_itself(app):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["origin"] = request.headers.get("origin")
        return _resp(body=b"ok")

    _fake_code_server(handler)
    TestClient(app).get("/vscode/", headers={"Origin": "http://localhost:7000"})

    # code-server rejects cross-origin handshakes by comparing Origin to its own
    # host; the browser's origin would never match, and the admin gate is the
    # real protection here.
    assert seen["origin"] == "http://upstream:8080"


def test_unreachable_upstream_reports_502(app, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _fake_code_server(handler)
    resp = TestClient(app).get("/vscode/")

    assert resp.status_code == 502


def test_unavailable_code_server_reports_503(app, monkeypatch):
    async def _not_ready(folder=""):
        return False, "code-server is not installed"
    monkeypatch.setattr(vsr.manager, "ensure_running", _not_ready)
    _fake_code_server(lambda request: _resp())

    async def _status():
        return {"mode": "unavailable"}
    monkeypatch.setattr(vsr.manager, "status", _status)

    resp = TestClient(app).get("/vscode/")
    assert resp.status_code == 503
    assert "not installed" in resp.json()["error"]


# --------------------------------------------------------------------------
# Authorization
# --------------------------------------------------------------------------

def _unguarded_app():
    """The router with the REAL require_admin, and no auth manager configured."""
    application = FastAPI()
    application.include_router(vsr.setup_vscode_routes())
    return application


def test_proxy_requires_admin_on_every_request(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(vsr.manager, "upstream", lambda: "http://upstream:8080")
    _fake_code_server(lambda request: _resp(body=b"workbench"))
    client = TestClient(_unguarded_app())

    # Not just the document: a sub-resource fetched later must be gated too,
    # otherwise a non-admin could drive the editor's APIs directly.
    assert client.get("/vscode/").status_code == 403
    # The slashless form serves the workbench rather than redirecting to it, so
    # it is a way in of its own and has to carry the same gate.
    assert client.get("/vscode").status_code == 403
    assert client.get("/vscode/stable-abc/static/main.js").status_code == 403
    assert client.get("/api/vscode/status").status_code == 403
    assert client.post("/api/vscode/start", json={}).status_code == 403


def test_websocket_rejects_unauthenticated_peer(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    client = TestClient(_unguarded_app())

    # WebSockets never reach AuthMiddleware (Starlette runs BaseHTTPMiddleware
    # for http scopes only), so the route does its own cookie check. A rejected
    # handshake surfaces as a failed connection.
    with pytest.raises(Exception):
        with client.websocket_connect("/vscode/?type=terminal"):
            pass


def test_websocket_rejects_non_admin_session(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")

    class _Auth:
        is_configured = True
        def validate_token(self, token):
            return token == "good"
        def get_username_for_token(self, token):
            return "regular"
        def is_admin(self, username):
            return False

    application = _unguarded_app()
    application.state.auth_manager = _Auth()
    client = TestClient(application)
    client.cookies.set("odysseus_session", "good")

    with pytest.raises(Exception):
        with client.websocket_connect("/vscode/?type=terminal"):
            pass


# --------------------------------------------------------------------------
# Framing / CSP
# --------------------------------------------------------------------------

def test_vscode_paths_are_framable_by_the_panel(app):
    _fake_code_server(lambda request: _resp(body=b"workbench"))
    resp = TestClient(app).get("/vscode/")

    # DENY (the app-wide default) would break the panel; anything laxer than
    # SAMEORIGIN would let a third-party page frame an IDE.
    assert resp.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in resp.headers["content-security-policy"]


def test_upstream_frame_ancestors_cannot_veto_the_panel(app):
    _fake_code_server(
        lambda request: _resp(200, {"content-security-policy": "default-src 'self'; frame-ancestors 'none'"})
    )
    resp = TestClient(app).get("/vscode/")

    csp = resp.headers["content-security-policy"]
    assert "frame-ancestors 'self'" in csp
    assert "frame-ancestors 'none'" not in csp
    # The rest of the workbench's policy has to survive — it needs directives
    # our app-wide CSP would never grant.
    assert "default-src 'self'" in csp


def test_upstream_x_frame_options_is_dropped(app):
    _fake_code_server(lambda request: _resp(200, {"x-frame-options": "DENY"}))
    resp = TestClient(app).get("/vscode/")

    assert resp.headers["x-frame-options"] == "SAMEORIGIN"


def test_non_vscode_paths_keep_the_strict_default():
    application = FastAPI()
    application.add_middleware(SecurityHeadersMiddleware)

    @application.get("/other")
    def other():
        return {"ok": True}

    resp = TestClient(application).get("/other")
    assert resp.headers["x-frame-options"] == "DENY"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "value,path,expected",
    [
        ("/login", "", "/vscode/login"),
        ("/vscode/login", "", "/vscode/login"),          # already prefixed — don't double it
        ("//evil.example/x", "", "//evil.example/x"),    # protocol-relative: not ours to rewrite
        # Relative targets are resolved against the upstream path rather than
        # passed through, so the result never depends on the browser sitting at
        # /vscode/ instead of /vscode.
        ("./relative", "", "/vscode/relative"),
        ("./relative", "stable-abc/page", "/vscode/stable-abc/relative"),
        ("../up", "stable-abc/page", "/vscode/up"),
    ],
)
def test_rewrite_location(value, path, expected):
    assert vsr._rewrite_location(value, path) == expected
