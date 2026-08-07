"""Newly released Claude models must appear in the curated list automatically.

The anthropic curated list used to pin generations ("claude-sonnet-4",
"claude-sonnet-4-5", …), so every model released after the list was written
(claude-opus-4-8, claude-sonnet-5, claude-opus-5, …) fell into the hidden
"extra" bucket even though /v1/models returned it — the user saw a stale
model list until someone edited the code. The list now matches by FAMILY
prefix with a bare "claude-" catch-all, and dated snapshots are demoted to
"extra" when their alias is also present (mirroring
claude_subscription.fetch_available_models).
"""
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

from routes.model_routes import _curate_models


# A plausible future /v1/models catalog: aliases + dated snapshots, unordered.
_CATALOG = [
    "claude-opus-4-8",
    "claude-opus-4-8-20260101",     # dated duplicate of the alias above
    "claude-opus-5",                # future release — must surface automatically
    "claude-sonnet-5",
    "claude-haiku-4-5",
    "claude-haiku-4-5-20251001",    # dated duplicate
    "claude-fable-5",
    "claude-newfamily-1",           # entirely new family name
    "claude-3-haiku-20240307",      # legacy dated id WITHOUT an alias — stays visible
]


def test_future_models_are_curated_not_hidden():
    curated, extra = _curate_models(list(_CATALOG), "anthropic")
    for mid in ("claude-opus-5", "claude-sonnet-5", "claude-fable-5",
                "claude-newfamily-1", "claude-opus-4-8", "claude-haiku-4-5"):
        assert mid in curated, f"{mid} must be in the curated list, got extra={extra}"


def test_dated_duplicates_are_demoted_to_extra():
    curated, extra = _curate_models(list(_CATALOG), "anthropic")
    assert "claude-opus-4-8-20260101" in extra
    assert "claude-haiku-4-5-20251001" in extra
    assert "claude-opus-4-8-20260101" not in curated


def test_dated_id_without_alias_stays_curated():
    # Legacy models are only listed in dated form — demoting those would
    # hide them entirely from the curated view.
    curated, _ = _curate_models(list(_CATALOG), "anthropic")
    assert "claude-3-haiku-20240307" in curated


def test_other_providers_unaffected_by_demotion():
    # The dated-suffix demotion is anthropic-specific; a hypothetical other
    # provider with date-suffixed ids keeps its normal curation behavior.
    curated, extra = _curate_models(["gpt-5", "gpt-5-20260101"], "openai")
    assert "gpt-5" in curated and "gpt-5-20260101" in curated
