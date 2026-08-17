"""The reviewer is told WHICH tests to run, rather than asked to work it out.

A Reviewer ran `pytest tests/` for the whole project in the background and then
polled it with `sleep 300`/`sleep 420` until its stage budget ran out — no
verdict, and the review lost. Whole-suite runs are the expensive habit: the
tests that cannot be affected by the change tell the reviewer nothing the coder
did not already know.

Which tests touch a changed module is a fact the harness can establish for free
from the tree, so — like the code graph and the column transitions — it is
computed rather than requested. The reviewer receives an explicit list built
from the files the coder actually wrote.
"""

import os

import pytest

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)
import src.ticket_pipeline as tp


@pytest.fixture
def project(tmp_path):
    """A minimal project: a few modules and tests that reference some of them."""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "static" / "js").mkdir(parents=True)

    (tmp_path / "src" / "billing.py").write_text("def charge(): ...\n")
    (tmp_path / "src" / "mailer.py").write_text("def send(): ...\n")
    (tmp_path / "static" / "js" / "board.js").write_text("export function draw() {}\n")

    # References the changed module the way a real test does.
    (tmp_path / "tests" / "test_billing_core.py").write_text(
        "import src.billing as b\ndef test_charge(): assert b\n")
    # References it by path (the static-asset test pattern).
    (tmp_path / "tests" / "test_board_render_js.py").write_text(
        "P = 'static/js/board.js'\ndef test_render(): assert P\n")
    # Unrelated — must NOT be selected.
    (tmp_path / "tests" / "test_mailer_retry.py").write_text(
        "import src.mailer as m\ndef test_send(): assert m\n")
    (tmp_path / "tests" / "test_unrelated.py").write_text(
        "def test_nothing(): assert True\n")
    return tmp_path


def _sel(project, changed):
    return tp._related_tests(str(project), [str(project / c) for c in changed])


def test_only_tests_that_reference_the_change_are_selected(project):
    tests, unsafe = _sel(project, ["src/billing.py"])
    assert tests == ["tests/test_billing_core.py"]
    assert unsafe is False


def test_a_test_referencing_the_file_by_path_is_found(project):
    """Static assets have no import to follow, so the path is the signal."""
    tests, _ = _sel(project, ["static/js/board.js"])
    assert tests == ["tests/test_board_render_js.py"]


def test_the_coders_own_new_tests_are_always_included(project):
    tests, _ = _sel(project, ["src/mailer.py", "tests/test_unrelated.py"])
    assert "tests/test_unrelated.py" in tests      # it wrote it; it runs
    assert "tests/test_mailer_retry.py" in tests   # and what references mailer
    assert "tests/test_billing_core.py" not in tests


def test_touching_shared_test_config_flags_the_selection_as_unsafe(project):
    """conftest.py can affect any test, so a reference-built list is no longer
    a floor and the reviewer has to be told so."""
    (project / "tests" / "conftest.py").write_text("# shared\n")
    tests, unsafe = _sel(project, ["tests/conftest.py"])
    assert unsafe is True
    block = tp._test_scope_block([str(project / "tests" / "conftest.py")], str(project))
    assert "NOT a reliable floor" in block


def test_a_project_with_no_tests_gets_no_block(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    assert tp._test_scope_block([str(tmp_path / "src" / "a.py")], str(tmp_path)) == ""


def test_no_matching_test_does_not_invite_a_full_run(project):
    """The failure mode to avoid: 'nothing matched' must not read as
    'so run everything'."""
    (project / "src" / "orphan.py").write_text("y = 2\n")
    block = tp._test_scope_block([str(project / "src" / "orphan.py")], str(project))
    assert "no existing test" in block
    assert "Do NOT fall back to running the whole suite" in block
    assert "exercising the code yourself" in block


def test_the_block_names_the_files_and_forbids_the_whole_suite(project):
    block = tp._test_scope_block([str(project / "src" / "billing.py")], str(project))
    assert "tests/test_billing_core.py" in block
    assert "RUN THESE, NOT THE WHOLE SUITE" in block
    assert "python -m pytest -q tests/test_billing_core.py" in block
    # The command must be runnable as printed, never elided into an example.
    assert "…" not in block
    # It must not read as a cap on the review itself, only on the test run.
    assert "FLOOR" in block


def test_selection_is_bounded(project):
    """A change to a core module must not paste hundreds of paths into the
    prompt, or the listing itself becomes the budget problem."""
    many = tp._MAX_SELECTED_TESTS + 10
    for i in range(many):
        (project / "tests" / f"test_gen_{i}.py").write_text("import src.billing\n")
    tests, _ = _sel(project, ["src/billing.py"])
    assert len(tests) == many + 1                    # the selector finds them all
    block = tp._test_scope_block([str(project / "src" / "billing.py")], str(project))
    assert block.count("\n- ") <= tp._MAX_SELECTED_TESTS
    assert "more" in block                           # and says what it withheld


def test_a_broken_workspace_never_breaks_the_review():
    """The selection is an accelerator; it must fail silently."""
    assert tp._related_tests("/nonexistent/workspace", ["/nonexistent/x.py"]) == ([], False)
    assert tp._test_scope_block(None, None) == ""
    assert tp._test_scope_block([], None) == ""


def test_it_runs_fast_enough_to_sit_in_the_prompt_path(project):
    """It is built synchronously while assembling the reviewer's message."""
    import time
    for i in range(200):
        (project / "tests" / f"test_bulk_{i}.py").write_text("import src.mailer\n" + "# pad\n" * 200)
    start = time.perf_counter()
    tp._related_tests(str(project), [str(project / "src" / "billing.py")])
    assert time.perf_counter() - start < 2.0


def test_python_selection_ignores_the_bare_basename(tmp_path):
    """"settings.py" appears in prose and unrelated paths; matching it tripled
    the selection for that module and added nothing."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "settings.py").write_text("A = 1\n")
    (tmp_path / "tests" / "test_mentions_only.py").write_text(
        "# this test merely talks about settings.py in a comment\n"
        "def test_x(): assert True\n")
    tests, _ = tp._related_tests(str(tmp_path), [str(tmp_path / "src" / "settings.py")])
    assert tests == []


def test_it_finds_the_real_tests_for_this_repos_own_pipeline():
    """End-to-end against the actual tree, not a fixture: changing the pipeline
    must select its own test files and stay far below the whole suite."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tests, unsafe = tp._related_tests(root, [os.path.join(root, "src", "ticket_pipeline.py")])
    assert unsafe is False
    assert "tests/test_ticket_pipeline_stall.py" in tests
    assert "tests/test_ticket_pipeline_outcome.py" in tests
    total = sum(1 for _d, _s, fs in os.walk(os.path.join(root, "tests"))
                for f in fs if f.startswith("test_") and f.endswith(".py"))
    assert len(tests) < total * 0.15, f"selected {len(tests)} of {total} — too broad to help"
