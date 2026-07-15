"""Claude Subscription OAuth setup routes (authorize-URL + pasted-code flow).

Reuses the shared device-flow scaffolding for start/poll/cancel so the
frontend polling loop works unchanged; the Claude-specific twist is that the
user pastes the ``code#state`` string from the authorize callback page into
``/device/complete`` instead of the provider pushing an authorization event.
"""

import json
import logging
import threading
import uuid
from datetime import timedelta
from typing import Dict, Optional

from fastapi import Form, HTTPException, Request

from core.database import ModelEndpoint, ProviderAuthSession, SessionLocal, utcnow_naive
from core.middleware import require_admin
from routes.device_flow import (
    DeviceFlowPoll,
    DeviceFlowStart,
    PendingDeviceFlowStore,
    create_device_flow_router,
)
from src.auth_helpers import get_current_user
from src import claude_subscription

logger = logging.getLogger(__name__)

_DEVICE_FLOW_STORE = PendingDeviceFlowStore()
# Results of /device/complete, keyed by the flow's PKCE verifier (the only
# identifier both the complete route and the poll callback can see), picked up
# by the next poll.
_COMPLETED: Dict[str, Dict] = {}
_COMPLETED_LOCK = threading.Lock()


def _provision_endpoint(tokens: Dict, owner: Optional[str]) -> Dict:
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    if not access_token or not refresh_token:
        raise ValueError("Claude token response was missing access_token or refresh_token")

    base = claude_subscription.DEFAULT_CLAUDE_SUBSCRIPTION_BASE_URL
    models = claude_subscription.fetch_available_models(access_token)
    expires_at = utcnow_naive() + timedelta(seconds=claude_subscription.token_ttl_seconds(tokens))
    db = SessionLocal()
    try:
        auth = (
            db.query(ProviderAuthSession)
            .filter(
                ProviderAuthSession.provider == claude_subscription.CLAUDE_SUBSCRIPTION_PROVIDER,
                ProviderAuthSession.owner == owner,
            )
            .first()
        )
        if auth is None:
            auth = ProviderAuthSession(
                id=str(uuid.uuid4())[:8],
                provider=claude_subscription.CLAUDE_SUBSCRIPTION_PROVIDER,
                owner=owner,
                label="Claude Subscription",
                base_url=base,
                auth_mode="claude",
            )
            db.add(auth)
        auth.base_url = base
        auth.access_token = access_token
        auth.refresh_token = refresh_token
        auth.last_refresh = utcnow_naive()
        auth.expires_at = expires_at
        auth.auth_mode = "claude"

        ep = (
            db.query(ModelEndpoint)
            .filter(
                ModelEndpoint.base_url == base,
                ModelEndpoint.provider_auth_id == auth.id,
                ModelEndpoint.owner == owner,
            )
            .first()
        )
        if ep is None:
            ep = ModelEndpoint(
                id=str(uuid.uuid4())[:8],
                name="Claude Subscription",
                base_url=base,
                model_type="llm",
                endpoint_kind="api",
                owner=owner,
            )
            db.add(ep)
        ep.name = "Claude Subscription"
        ep.base_url = base
        ep.api_key = None
        ep.provider_auth_id = auth.id
        ep.is_enabled = True
        # The regular Anthropic adapter in llm_core handles tool calling.
        ep.supports_tools = True
        ep.model_type = "llm"
        ep.endpoint_kind = "api"
        ep.model_refresh_mode = "manual"
        ep.cached_models = json.dumps(models)
        db.commit()
        result = {
            "id": ep.id,
            "name": ep.name,
            "base_url": ep.base_url,
            "models": models,
        }
    finally:
        db.close()

    try:
        from routes.model_routes import _invalidate_models_cache

        _invalidate_models_cache()
    except Exception:
        pass
    return result


def _start_device_flow(request: Request, _form) -> DeviceFlowStart:
    pkce = claude_subscription.generate_pkce()
    authorize_url = claude_subscription.build_authorize_url(pkce["verifier"], pkce["challenge"])
    return DeviceFlowStart(
        pending={
            "verifier": pkce["verifier"],
            "owner": get_current_user(request) or None,
        },
        response={
            "authorize_url": authorize_url,
            "verification_uri": authorize_url,
            "requires_code_entry": True,
        },
        interval=3,
        expires_in=900,
    )


def _poll_device_flow(_request: Request, pending: Dict) -> DeviceFlowPoll:
    # The pasted-code exchange happens in /device/complete; polling only picks
    # up its result so the shared frontend poll loop terminates as usual.
    verifier = pending.get("verifier") or ""
    with _COMPLETED_LOCK:
        result = _COMPLETED.pop(verifier, None)
    if result is not None:
        return DeviceFlowPoll.authorized(result)
    return DeviceFlowPoll.pending()


def setup_claude_subscription_routes():
    router = create_device_flow_router(
        prefix="/api/claude-subscription",
        tags=["claude-subscription"],
        store=_DEVICE_FLOW_STORE,
        start_flow=_start_device_flow,
        poll_flow=_poll_device_flow,
    )

    @router.post("/device/complete")
    def device_complete(request: Request, poll_id: str = Form(...), code: str = Form(...)):
        """Exchange the pasted ``code#state`` string and provision the endpoint."""
        require_admin(request)
        payload = _DEVICE_FLOW_STORE.get_payload(poll_id)
        if payload is None:
            raise HTTPException(404, "Unknown or expired login session")
        try:
            parts = claude_subscription.split_pasted_code(code)
            tokens = claude_subscription.exchange_authorization_code(
                parts["code"], parts["state"], payload["verifier"]
            )
            result = _provision_endpoint(tokens, payload.get("owner"))
        except HTTPException:
            raise
        except Exception as exc:
            # A mistyped/partial paste should not kill the pending flow — the
            # user can correct the code and submit again.
            logger.warning("Claude Subscription code exchange failed: %s", exc)
            raise claude_subscription.to_http_exception(exc)
        with _COMPLETED_LOCK:
            _COMPLETED[payload["verifier"]] = result
        return {"status": "authorized", "endpoint": result}

    return router
