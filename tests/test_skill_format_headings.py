"""SKILL.md body parsing keeps a skill's own section headings.

parse_body() lifts four canonical sections (When to Use / Procedure / Pitfalls
/ Verification) into structured fields and puts everything else in body_extra.
It used to discard the heading line of every *other* section, so an imported
third-party SKILL.md came back as one anonymous run of prose: "## Workflow"
vanished while the "### Step 1..." beneath it survived (those don't match the
`## ` pattern), leaving orphaned sub-headings under no parent.
"""
from services.memory.skill_format import Skill, emit_body, parse_body

_IMPORTED = """\
Intro paragraph.

## When to Apply

Use it for UI work.

## Running the search tool

Invoke by full path:

```bash
python scripts/search.py "<query>" --domain <domain>
```

## Workflow

### Step 1: Analyze

Extract the requirements.

### Step 2: Generate

Build the design system.
"""


def test_unknown_headings_survive_parsing():
    out = parse_body(_IMPORTED)
    extra = out["body_extra"]
    for heading in ("## When to Apply", "## Running the search tool", "## Workflow"):
        assert heading in extra, f"{heading} was dropped"


def test_sub_headings_keep_their_parent():
    """### Step 1 is meaningless without the ## Workflow above it."""
    extra = parse_body(_IMPORTED)["body_extra"]
    assert extra.index("## Workflow") < extra.index("### Step 1: Analyze")
    assert extra.index("### Step 1: Analyze") < extra.index("### Step 2: Generate")


def test_canonical_headings_are_still_lifted_not_duplicated():
    body = "## When to Use\n\nWhen stuck.\n\n## Procedure\n\n- do a thing\n"
    out = parse_body(body)
    assert out["when_to_use"] == "When stuck."
    assert out["procedure"] == ["do a thing"]
    # Lifted, so they must NOT also sit in the free-text tail.
    assert "When to Use" not in out["body_extra"]
    assert "Procedure" not in out["body_extra"]


def test_prose_before_the_first_heading_is_kept():
    assert parse_body(_IMPORTED)["body_extra"].startswith("Intro paragraph.")


def test_round_trip_is_stable():
    """parse → emit → parse must not keep rewriting the document."""
    once = parse_body(_IMPORTED)
    emitted = emit_body(once)
    twice = parse_body(emitted)
    assert twice["body_extra"] == parse_body(emit_body(twice))["body_extra"]
    for heading in ("## When to Apply", "## Running the search tool", "## Workflow"):
        assert heading in emitted


def test_full_skill_round_trip_preserves_structure():
    md = "---\nname: imported-thing\ndescription: \"x\"\n---\n\n" + _IMPORTED
    out = Skill.from_markdown(md).to_markdown()
    for heading in ("## When to Apply", "## Running the search tool", "## Workflow"):
        assert heading in out
    assert "### Step 1: Analyze" in out
    assert 'python scripts/search.py' in out
