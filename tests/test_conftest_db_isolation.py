"""The test suite must not inherit the deployment's database.

`docker-compose.yml` sets `DATABASE_URL=sqlite:///./data/app.db` for the server.
The root conftest used to `setdefault()` the in-memory URL, so any suite run
inside the container inherited that value instead — and the ticket AI's agents
run pytest inside the container. The suite therefore wrote to a real 29 MB
application database sitting in the working tree rather than to `:memory:`.

That is the hazard being closed here, and it is about data, not speed: measured
both ways, the suite takes the same ~145s. A real test/CI database is still
reachable, but only by asking for it by name, so no deployment variable can be
mistaken for a test one.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

_PROBE = textwrap.dedent(
    """
    import sys
    sys.path.insert(0, "tests")
    sys.path.insert(0, ".")
    import conftest            # noqa: F401  (its import-time env work is the subject)
    import core.database as cdb
    print(cdb.DATABASE_URL)
    """
)


#: Cleared for every probe unless the case sets it. Otherwise the suite's OWN
#: environment leaks in: run the tests with ODYSSEUS_TEST_DATABASE_URL set (as
#: when measuring against a file-backed DB) and the subprocess inherits it, so
#: the cases asserting the in-memory default fail for a reason that has nothing
#: to do with the behaviour under test.
_DB_VARS = ("DATABASE_URL", "ODYSSEUS_TEST_DATABASE_URL")


def _effective_url(**env_overrides) -> str:
    """The DATABASE_URL core.database actually binds, under a given environment.

    Runs in a fresh interpreter: core.database binds the URL at import time, so
    an in-process check would only ever see this session's already-bound value.
    """
    env = {k: v for k, v in os.environ.items() if k not in _DB_VARS}
    env.update(env_overrides)
    env.pop("PYTEST_CURRENT_TEST", None)
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=_ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


def test_a_deployment_database_url_is_not_inherited():
    """The exact container setting must not redirect the suite."""
    assert _effective_url(DATABASE_URL="sqlite:///./data/app.db") == "sqlite:///:memory:"


def test_no_database_url_still_gets_the_in_memory_default():
    assert _effective_url() == "sqlite:///:memory:"


def test_a_real_test_database_can_still_be_asked_for_by_name(tmp_path):
    """The escape hatch survives — it just cannot be triggered by accident."""
    db = tmp_path / "ci.db"
    url = f"sqlite:///{db}"
    assert _effective_url(ODYSSEUS_TEST_DATABASE_URL=url) == url
    # And it wins over a stray deployment value rather than being overridden.
    assert _effective_url(ODYSSEUS_TEST_DATABASE_URL=url,
                          DATABASE_URL="sqlite:///./data/app.db") == url
