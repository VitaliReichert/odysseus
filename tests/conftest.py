"""Shared test configuration - ensure project root is on sys.path and stub heavy deps."""
import sys
import os
import types
import importlib.util
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Importing core.database below runs init_db() at import time, and its default
# (sqlite:///./data/app.db) can't be opened in a clean worktree because SQLite
# won't create the missing ./data parent dir - pytest then dies during
# collection, before any test module loads. Use an in-memory DB for the test
# session so collection is deterministic and writes no repo-local artifacts.
#
# This ASSIGNS rather than setdefault()s, because a DATABASE_URL inherited from
# the surrounding process is not a decision about where tests should write. The
# app container sets DATABASE_URL=sqlite:///./data/app.db for the server, and
# every suite run inside it silently inherited that - including the ticket AI's,
# which runs pytest in there. The suite then wrote to a real 29 MB database in
# the working tree instead of :memory:. That is the reason for this line: a test
# run must not be able to touch application data by inheriting a variable nobody
# aimed at it. (It is NOT a speed fix - measured, the suite takes the same ~145s
# either way.)
#
# A genuine test/CI database is still supported, but it has to be asked for by
# name so a deployment variable can never be mistaken for one.
os.environ["DATABASE_URL"] = (
    os.environ.get("ODYSSEUS_TEST_DATABASE_URL") or "sqlite:///:memory:"
)

# Pre-import real heavy modules BEFORE any test file's module-level stubs can
# replace them with MagicMock. Some test files (e.g. test_llm_core_sanitize_*)
# stub sqlalchemy/core.database at module scope with `if mod not in sys.modules`,
# which fires during collection. If the real module hasn't been imported yet,
# the stub wins and contaminates every subsequent test that needs the real ORM.
try:
    import sqlalchemy  # noqa: F401
    import sqlalchemy.orm  # noqa: F401
    import core.database  # noqa: F401
    import src.database
except ImportError:
    pass  # not installed - the stubs below will handle it

def _has_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except (ImportError, ValueError):
        return False


# Stub optional dependencies only when they are not installed. Do not replace
# real FastAPI/Starlette/Pydantic modules: route tests import their subpackages.
for mod_name in [
    "sqlalchemy", "sqlalchemy.orm", "sqlalchemy.types", "sqlalchemy.ext", "sqlalchemy.ext.declarative",
    "sqlalchemy.ext.hybrid", "sqlalchemy.sql", "sqlalchemy.sql.expression",
    "sqlalchemy.sql.sqltypes", "bcrypt", "pyotp",
    "httpx", "fastapi", "fastapi.responses", "fastapi.routing",
    "starlette", "starlette.responses", "starlette.middleware", "starlette.middleware.base",
    "pydantic",
]:
    if mod_name not in sys.modules and not _has_module(mod_name):
        sys.modules[mod_name] = MagicMock()

if "src.database" not in sys.modules:
    _db = types.ModuleType("src.database")
    _db.SessionLocal = MagicMock()
    _db.ModelEndpoint = MagicMock()
    sys.modules["src.database"] = _db

# Pre-import core.models before test_agent_loop.py's module-level stubs
# run (it replaces sys.modules['core.models'] with a MagicMock during
# collection, which breaks session import in subsequent tests).
import core.models  # noqa: E402

def pytest_configure(config):
    """Register the dynamic taxonomy ``sub_*`` markers before collection.

    The stable ``area_*`` markers are declared in ``pyproject.toml``. The
    per-file ``sub_*`` markers are derived from the test filenames here so that
    unknown-mark warnings still surface genuine typos outside the taxonomy. This
    only registers marker names; it imports no production module.
    """
    import pathlib
    from tests._taxonomy import discover_markers

    tests_dir = pathlib.Path(__file__).parent
    paths = list(tests_dir.rglob("test_*.py")) + list(tests_dir.rglob("*_test.py"))
    for marker_name in discover_markers(paths):
        if marker_name.startswith("sub_"):
            config.addinivalue_line("markers", f"{marker_name}: taxonomy sub-area marker")


def pytest_collection_modifyitems(config, items):
    """Tag each collected test with its taxonomy ``area_*`` and ``sub_*`` markers.

    Collection-time only: this adds markers and nothing else. It does not skip,
    reorder, or deselect tests, mutate fixtures or the environment, or import any
    production module. See ``tests/_taxonomy.py`` for the classification rules.
    """
    import pytest
    from tests._taxonomy import markers_for_path

    for item in items:
        path = getattr(item, "path", None) or item.fspath
        for marker_name in markers_for_path(path):
            item.add_marker(getattr(pytest.mark, marker_name))


# Modules written against upstream's fail-closed external-context gate. This
# fork ships the gate OFF (see src.tool_capabilities.external_context_gate_enabled),
# so these would all fail on the shipped default — but deleting ~80 real
# assertions would leave the gate untested the day it is switched back on.
# Enable it for exactly these modules; everything else runs the shipped default.
_GATE_ENFORCING_MODULES = frozenset({
    "test_external_context_tool_gate",
})


def _module_basename(request) -> str:
    module = getattr(request, "module", None)
    name = getattr(module, "__name__", "") or ""
    return name.rsplit(".", 1)[-1]


import pytest as _pytest_for_gate_fixture


@_pytest_for_gate_fixture.fixture(autouse=True)
def _external_context_gate_env(request, tmp_path_factory):
    """Pin ODYSSEUS_EXTERNAL_CONTEXT_GATE per module.

    Explicit in both directions so an inherited value from the surrounding
    process cannot silently decide whether the gate enforces during a run.

    The gate modules also get an EMPTY data dir. Installed skills are injected
    into every agent run wrapped as untrusted context with
    ``tool_gate_untrusted``, which arms the gate before the first tool call —
    so on a checkout with populated ``data/skills`` these tests measure the
    developer's skill library rather than the gate. Upstream only passes them
    because its CI checkout has no skills.

    Deliberately does NOT use ``monkeypatch``: an autouse conftest fixture that
    requests it makes monkeypatch set up before every module-level autouse
    fixture, which flips teardown order and lets env restoration run after
    module fixtures that reload config on teardown (see
    tests/test_upload_limits_centralized.py).
    """
    import os as _os

    import src.constants as _constants

    key = "ODYSSEUS_EXTERNAL_CONTEXT_GATE"
    previous = _os.environ.get(key)
    previous_data_dir = _constants.DATA_DIR
    if _module_basename(request) in _GATE_ENFORCING_MODULES:
        _os.environ[key] = "on"
        _constants.DATA_DIR = str(tmp_path_factory.mktemp("gate_data_dir"))
    else:
        _os.environ.pop(key, None)
    try:
        yield
    finally:
        if previous is None:
            _os.environ.pop(key, None)
        else:
            _os.environ[key] = previous
        _constants.DATA_DIR = previous_data_dir
