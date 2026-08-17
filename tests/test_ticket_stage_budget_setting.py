"""The abort comment tells the user to raise a setting — it must be real.

When a stage ran out of time the pipeline posted:

    … raise the limit in Settings → Ticket AI Agents → Reviewer → max_seconds
    if the work genuinely needs longer.

That advice could not be followed. ``max_seconds`` existed only as a key
``_stage_seconds`` looked for: it was absent from ``DEFAULT_SETTINGS``, absent
from the settings panel, and — worst — the panel's ``collect()`` rebuilds
``ticket_agents`` from a fixed key set and POSTs it as a whole object, so a
value hand-added to settings.json was silently dropped the next time anyone
touched that panel.

So the knob has to survive the whole round trip: stored shape → form field →
collect() → what the pipeline reads back.
"""

import re
from pathlib import Path

import src.ticket_pipeline as tp
from src.settings import DEFAULT_SETTINGS

_ROOT = Path(__file__).resolve().parent.parent
_SETTINGS_JS = (_ROOT / "static" / "js" / "settings.js").read_text(encoding="utf-8")
_INDEX_HTML = (_ROOT / "static" / "index.html").read_text(encoding="utf-8")

STAGES = ("formulator", "coder", "reviewer")


def test_every_stage_has_a_budget_in_the_stored_shape():
    agents = DEFAULT_SETTINGS["ticket_agents"]
    for stage in STAGES:
        assert "max_seconds" in agents[stage], f"{stage} cannot be given a time budget"
        assert "stall_seconds" in agents[stage], f"{stage} has no wedge-detector override"
        # 0 = "use the stage default", never "no bound".
        assert agents[stage]["max_seconds"] == 0
        assert agents[stage]["stall_seconds"] == 0


def test_the_settings_panel_offers_the_field_it_is_told_to_change():
    for stage in STAGES:
        assert f'id="set-ta-{stage}-seconds"' in _INDEX_HTML, \
            f"no Max seconds input for {stage}"


def test_saving_the_panel_does_not_drop_the_budget():
    """The regression: collect() sends a whole replacement object, so a key it
    forgets is a key the user loses."""
    collect = _SETTINGS_JS[_SETTINGS_JS.index("function collect()"):]
    collect = collect[:collect.index("\n  async function save()")]
    for key in ("max_rounds", "max_seconds", "stall_seconds"):
        assert re.search(rf"\b{key}\s*:", collect), f"collect() drops {key}"
    # And what it collects has to be loaded back, or the field resets on reload.
    assert "c.seconds.value = cfg.max_seconds" in _SETTINGS_JS


def test_the_pipeline_reads_the_key_the_panel_writes(monkeypatch):
    """Names must match end to end — a typo here is invisible until a stage
    silently keeps running on the default."""
    cfg = {"max_seconds": 5400, "stall_seconds": 1500, "tool_timeout": 600}
    monkeypatch.setattr(tp, "get_stage_config", lambda stage: cfg)

    stall, ceiling = tp._stage_deadlines("reviewer")
    assert ceiling == 5400
    assert stall == 1500


def test_the_abort_comment_points_at_a_field_that_exists():
    """The comment's wording and the form label must not drift apart."""
    src = (_ROOT / "src" / "ticket_pipeline.py").read_text(encoding="utf-8")
    ceiling_msg = src[src.index("hit its {ceiling / 60:.0f} min ceiling"):]
    ceiling_msg = ceiling_msg[:ceiling_msg.index("summary = ")]
    label = re.search(r"'(Max seconds)'", ceiling_msg)
    assert label, "the ceiling comment must name the field to raise"
    assert f">{label.group(1)}<" in _INDEX_HTML, \
        "the comment names a label that is not in the settings form"
