"""The Formulator must COMPLETE a feature request, not just narrow it.

The preamble used to carry a triple lock — "do NOT add scope", "choose the most
conservative reading", "do not expand the task" — so the only move it could make
on an underspecified ticket was to shrink it. A ticket saying "add a car to the
game" produced a spec for a car that renders and nothing else: no getting in, no
driving, no getting out. That is not a conservative spec, it is an incomplete
one, and the coder duly shipped something unusable.

The rule now is: spec the whole of what was asked for (including the parts a
person assumes without writing them down), keep genuinely separate neighbouring
features out, and leave narrow tickets narrow. These tests pin all three, plus
the two spots the old constraint lived, so it cannot creep back in.

Wording is free to change — each test looks for the INTENT via several
alternatives, not one exact phrase.
"""

import inspect
import re

import src.ticket_pipeline as tp


FORMULATOR = tp.CORE_PREAMBLE["formulator"]


def _has_any(text, *needles):
    low = text.lower()
    return [n for n in needles if n.lower() in low]


def test_no_blanket_do_not_expand_lock():
    """The phrases that made the stage constraint-only must be gone."""
    banned = _has_any(
        FORMULATOR,
        "do not expand the task",
        "do NOT add scope",
        "most conservative reading",
        "KEEP THE CORE TASK IDENTICAL",
    )
    assert not banned, (
        f"Formulator preamble still carries a blanket no-expansion lock: {banned}. "
        "That is what made it spec a car nobody can drive — it can only narrow."
    )


def test_directs_the_spec_to_cover_implied_requirements():
    assert _has_any(
        FORMULATOR,
        "would assume without writing them down",
        "implied parts",
        "spec the WHOLE of what was asked for",
    ), "Formulator is not told to cover what the request implies, only what it literally says."


def test_keeps_adjacent_features_out_of_scope():
    """Completion must not become annexation — neighbours go to Out of scope."""
    assert _has_any(
        FORMULATOR,
        "leave out separate features",
        "adjacent ideas",
        "never smuggle them into Steps",
    ), "Nothing stops 'complete the feature' from turning into 'build the neighbouring features too'."


def test_narrow_tickets_stay_narrow():
    """The guard the user did not ask for but would notice immediately.

    Without it, 'complete the feature' inflates every one-line bug fix.
    """
    assert _has_any(
        FORMULATOR,
        "SCALE TO THE REQUEST",
        "stays exactly that size",
        "not inflating every ticket",
    ), "A bug report or an explicitly narrow ticket would get inflated into a project."


def test_out_of_scope_section_collects_the_left_out_ideas():
    """The section has to be the documented home for them, or they get dropped."""
    m = re.search("## Out of scope\n(.+?)\n", FORMULATOR)
    assert m, "Out-of-scope section description not found in the mandated spec structure."
    assert _has_any(m.group(1), "deliberately not included", "adjacent ideas"), (
        "Out of scope still only means 'what must NOT be changed', so the ideas the "
        "Formulator consciously left out have nowhere to go and vanish."
    )


def test_acceptance_criteria_cover_implied_parts():
    """The reviewer tests exactly the criteria — implied work must land there.

    If the implied parts only appear in Steps, the reviewer never checks them
    and a PASS means nothing about whether the feature is usable.
    """
    m = re.search("## Acceptance criteria\n(.+?)\n", FORMULATOR)
    assert m, "Acceptance-criteria section description not found."
    assert _has_any(m.group(1), "implied parts", "not just the sentence"), (
        "Acceptance criteria are not told to cover the implied parts of the feature."
    )


def test_synthesis_pass_does_not_re_impose_conservatism():
    """The deep-think pass is where the spec is actually written.

    _spec_rescue(out_of_steps=False) is the DEFAULT finalization whenever a
    stage effort is configured (xhigh for the formulator), so a 'resolve
    ambiguities conservatively' there silently overrides the preamble at the
    one moment that decides the spec.
    """
    body = inspect.getsource(tp._spec_rescue)
    assert "resolve ambiguities conservatively" not in body.replace("\n", " "), (
        "The synthesis prompt re-imposes the conservative reading the preamble just dropped."
    )
    assert _has_any(body, "spec the whole feature", "deliberately left out"), (
        "The synthesis prompt does not carry the completion directive, so the "
        "final spec-writing call is not told to cover the implied requirements."
    )


def test_core_task_is_still_protected():
    """Completing the ask must not license replacing it."""
    assert _has_any(
        FORMULATOR,
        "never swap it for a different task",
        "never drop part of it",
    ), "Nothing stops the Formulator from substituting a different task for the user's."
