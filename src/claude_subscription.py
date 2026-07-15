"""Claude subscription (Claude Pro/Max) OAuth helpers.

This provider is intentionally separate from Anthropic API-key endpoints. It
uses the same OAuth authorization-code + PKCE flow as Claude Code: the user
opens an authorize URL on claude.ai, approves, and pastes the displayed
``code#state`` string back into Odysseus. Refresh tokens are stored
server-side (ProviderAuthSession) and a fresh bearer token is resolved at
request time. Mirrors src/chatgpt_subscription.py.

Wire details that differ from API-key auth (see routes/claude_subscription_routes.py
for provisioning): requests authenticate with ``Authorization: Bearer sk-ant-oat…``
plus the ``anthropic-beta: oauth-2025-04-20`` header (NOT ``x-api-key``), and the
first system block must identify the client as Claude Code — subscription-scoped
tokens reject other callers (src/llm_core.py injects it).
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import threading
from datetime import timedelta
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException

DEFAULT_CLAUDE_SUBSCRIPTION_BASE_URL = (
    os.getenv("CLAUDE_SUBSCRIPTION_BASE_URL", "").strip().rstrip("/")
    or "https://api.anthropic.com"
)
CLAUDE_SUBSCRIPTION_PROVIDER = "claude-subscription"
# Claude Code's public OAuth client — the flow Anthropic ships for
# subscription-based (Pro/Max) access from a CLI.
CLAUDE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_OAUTH_AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
CLAUDE_OAUTH_TOKEN_URL = "https://console.anthropic.com/v1/oauth/token"
CLAUDE_OAUTH_REDIRECT_URI = "https://console.anthropic.com/oauth/code/callback"
CLAUDE_OAUTH_SCOPES = "org:create_api_key user:profile user:inference"
CLAUDE_OAUTH_BETA_HEADER = "oauth-2025-04-20"
CLAUDE_ACCESS_TOKEN_REFRESH_SKEW_SECONDS = 300
# Access tokens are opaque (sk-ant-oat…), not JWTs — expiry only arrives as
# `expires_in` at issue time. Fall back conservatively if it's ever missing.
CLAUDE_ACCESS_TOKEN_DEFAULT_TTL_SECONDS = 3600
# Exact first-system-block identity subscription tokens are accepted for.
CLAUDE_CODE_SYSTEM_PROMPT = "You are Claude Code, Anthropic's official CLI for Claude."

_AUTH_REFRESH_LOCKS: dict[str, threading.Lock] = {}
_AUTH_REFRESH_LOCKS_GUARD = threading.Lock()


def _database_handles():
    from core.database import ProviderAuthSession, SessionLocal, utcnow_naive
    return ProviderAuthSession, SessionLocal, utcnow_naive


def _refresh_lock_for(auth_id: str) -> threading.Lock:
    with _AUTH_REFRESH_LOCKS_GUARD:
        lock = _AUTH_REFRESH_LOCKS.get(auth_id)
        if lock is None:
            lock = threading.Lock()
            _AUTH_REFRESH_LOCKS[auth_id] = lock
        return lock


class ClaudeSubscriptionError(RuntimeError):
    """Base error for Claude subscription provider failures."""


class ClaudeSubscriptionReauthRequired(ClaudeSubscriptionError):
    """Stored OAuth credentials are invalid or expired beyond refresh."""


class ClaudeSubscriptionRateLimited(ClaudeSubscriptionError):
    """Upstream quota/rate limit; reconnecting will not fix it."""


class ClaudeSubscriptionAuthNotFound(ClaudeSubscriptionError):
    """No matching owner-scoped auth session exists."""


def is_claude_oauth_token(token: Optional[str]) -> bool:
    """True for Anthropic OAuth access tokens (vs. sk-ant-api… API keys)."""
    return isinstance(token, str) and token.startswith("sk-ant-oat")


def claude_headers(access_token: Optional[str]) -> Dict[str, str]:
    headers = {
        "anthropic-version": "2023-06-01",
        "anthropic-beta": CLAUDE_OAUTH_BETA_HEADER,
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return headers


def generate_pkce() -> Dict[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return {"verifier": verifier, "challenge": challenge}


def build_authorize_url(verifier: str, challenge: str) -> str:
    params = {
        "code": "true",
        "client_id": CLAUDE_OAUTH_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": CLAUDE_OAUTH_REDIRECT_URI,
        "scope": CLAUDE_OAUTH_SCOPES,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        # The callback page shows the user `code#state`; using the verifier as
        # state lets the token exchange double-check the pasted pair.
        "state": verifier,
    }
    return f"{CLAUDE_OAUTH_AUTHORIZE_URL}?{urlencode(params)}"


def split_pasted_code(raw: str) -> Dict[str, str]:
    """Split the pasted ``code#state`` string from the authorize callback page."""
    raw = (raw or "").strip().strip("'\"")
    if not raw:
        raise ClaudeSubscriptionError("No authorization code was provided.")
    if "#" in raw:
        code, state = raw.split("#", 1)
    else:
        code, state = raw, ""
    return {"code": code.strip(), "state": state.strip()}


def _raise_for_oauth_response(response: httpx.Response, action: str) -> None:
    if response.status_code < 400:
        return
    code = ""
    message = f"Claude Subscription {action} failed with HTTP {response.status_code}."
    try:
        payload = response.json()
        err = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("type") or "").strip()
            msg = err.get("message")
            if msg:
                message = f"Claude Subscription {action} failed: {msg}"
        elif isinstance(err, str):
            code = err.strip()
            desc = payload.get("error_description") or payload.get("message")
            if desc:
                message = f"Claude Subscription {action} failed: {desc}"
    except Exception:
        pass
    if response.status_code == 429:
        raise ClaudeSubscriptionRateLimited(
            "Claude Subscription quota or rate limit was reached. Credentials are still valid."
        )
    if response.status_code in (400, 401, 403) or code in {"invalid_grant", "invalid_token", "invalid_request"}:
        raise ClaudeSubscriptionReauthRequired(message)
    raise ClaudeSubscriptionError(message)


def _json_or_error(response: httpx.Response, action: str) -> Dict[str, Any]:
    _raise_for_oauth_response(response, action)
    try:
        data = response.json()
    except Exception as exc:
        raise ClaudeSubscriptionError(f"Claude Subscription {action} returned invalid JSON.") from exc
    if not isinstance(data, dict):
        raise ClaudeSubscriptionError(f"Claude Subscription {action} returned an unexpected response.")
    return data


def exchange_authorization_code(code: str, state: str, code_verifier: str, timeout: float = 20.0) -> Dict[str, Any]:
    response = httpx.post(
        CLAUDE_OAUTH_TOKEN_URL,
        json={
            "grant_type": "authorization_code",
            "code": code,
            "state": state or code_verifier,
            "client_id": CLAUDE_OAUTH_CLIENT_ID,
            "redirect_uri": CLAUDE_OAUTH_REDIRECT_URI,
            "code_verifier": code_verifier,
        },
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )
    data = _json_or_error(response, "token exchange")
    if not data.get("access_token"):
        raise ClaudeSubscriptionReauthRequired("Claude token exchange did not return an access token.")
    return data


def refresh_oauth_tokens(refresh_token: str, timeout: float = 20.0) -> Dict[str, Any]:
    if not refresh_token:
        raise ClaudeSubscriptionReauthRequired(
            "Claude Subscription is missing a refresh token. Reconnect the provider."
        )
    response = httpx.post(
        CLAUDE_OAUTH_TOKEN_URL,
        json={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": CLAUDE_OAUTH_CLIENT_ID,
        },
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )
    data = _json_or_error(response, "token refresh")
    if not data.get("access_token"):
        raise ClaudeSubscriptionReauthRequired("Claude token refresh did not return an access token.")
    return data


def token_ttl_seconds(data: Dict[str, Any]) -> int:
    try:
        ttl = int(data.get("expires_in") or 0)
    except (TypeError, ValueError):
        ttl = 0
    return ttl if ttl > 0 else CLAUDE_ACCESS_TOKEN_DEFAULT_TTL_SECONDS


# Current-generation aliases, used when /v1/models is unreachable with an
# OAuth token — mirrors the hardcoded Anthropic fallback in model_routes.
FALLBACK_MODELS = [
    "claude-opus-4-8",
    "claude-sonnet-5",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
]


def fetch_available_models(access_token: str, timeout: float = 10.0) -> list[str]:
    if not access_token:
        return list(FALLBACK_MODELS)
    # /v1/models paginates (default page size 20) — without following has_more
    # the newest models (which sit on later pages) are silently missing.
    entries: list[dict] = []
    after_id = None
    try:
        for _ in range(10):  # safety cap
            params = {"limit": 1000}
            if after_id:
                params["after_id"] = after_id
            response = httpx.get(
                f"{DEFAULT_CLAUDE_SUBSCRIPTION_BASE_URL}/v1/models",
                headers=claude_headers(access_token),
                params=params,
                timeout=timeout,
            )
            if response.status_code != 200:
                return list(FALLBACK_MODELS)
            data = response.json()
            page = data.get("data", []) if isinstance(data, dict) else []
            entries.extend(e for e in page if isinstance(e, dict))
            if not (isinstance(data, dict) and data.get("has_more") and data.get("last_id")):
                break
            after_id = data.get("last_id")
    except Exception:
        return list(FALLBACK_MODELS)

    # Newest first (ISO timestamps sort lexicographically), then drop dated
    # duplicates (claude-opus-4-20250514) when their alias (claude-opus-4) is
    # also listed — the raw catalog is unordered and full of both variants.
    entries.sort(key=lambda e: str(e.get("created_at") or ""), reverse=True)
    ids: list[str] = []
    seen: set[str] = set()
    for e in entries:
        mid = e.get("id")
        if isinstance(mid, str) and mid.strip() and mid not in seen:
            seen.add(mid)
            ids.append(mid.strip())
    import re as _re
    def _is_dated_duplicate(mid: str) -> bool:
        m = _re.match(r"^(.*)-\d{8}$", mid)
        return bool(m and m.group(1) in seen)
    models = [m for m in ids if not _is_dated_duplicate(m)]
    return models or list(FALLBACK_MODELS)


def access_token_is_expiring(expires_at, utcnow, skew_seconds: int = CLAUDE_ACCESS_TOKEN_REFRESH_SKEW_SECONDS) -> bool:
    if expires_at is None:
        return True
    return expires_at <= utcnow + timedelta(seconds=int(skew_seconds))


def resolve_runtime_credentials(auth_id: str, owner: Optional[str] = None, *, force_refresh: bool = False) -> Dict[str, Any]:
    ProviderAuthSession, SessionLocal, utcnow_naive = _database_handles()
    db = SessionLocal()
    try:
        q = db.query(ProviderAuthSession).filter(
            ProviderAuthSession.id == auth_id,
            ProviderAuthSession.provider == CLAUDE_SUBSCRIPTION_PROVIDER,
        )
        if owner:
            q = q.filter(ProviderAuthSession.owner == owner)
        row = q.first()
        if row is None:
            raise ClaudeSubscriptionAuthNotFound("Claude Subscription credentials were not found for this user.")

        access_token = row.access_token or ""
        if force_refresh or access_token_is_expiring(row.expires_at, utcnow_naive()):
            with _refresh_lock_for(auth_id):
                db.refresh(row)
                access_token = row.access_token or ""
                if force_refresh or access_token_is_expiring(row.expires_at, utcnow_naive()):
                    refreshed = refresh_oauth_tokens(row.refresh_token or "")
                    row.access_token = refreshed["access_token"]
                    if refreshed.get("refresh_token"):
                        row.refresh_token = refreshed["refresh_token"]
                    row.last_refresh = utcnow_naive()
                    row.expires_at = utcnow_naive() + timedelta(seconds=token_ttl_seconds(refreshed))
                    db.commit()
                    db.refresh(row)
            access_token = row.access_token or ""

        return {
            "provider": CLAUDE_SUBSCRIPTION_PROVIDER,
            "base_url": (row.base_url or DEFAULT_CLAUDE_SUBSCRIPTION_BASE_URL).rstrip("/"),
            "api_key": access_token,
            "auth_mode": row.auth_mode or "claude",
        }
    finally:
        db.close()


def to_http_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, ClaudeSubscriptionRateLimited):
        return HTTPException(429, str(exc))
    if isinstance(exc, (ClaudeSubscriptionReauthRequired, ClaudeSubscriptionAuthNotFound)):
        return HTTPException(401, f"{exc} Reconnect the provider.")
    return HTTPException(502, str(exc))
