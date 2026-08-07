# tests/test_vscode_manager.py
"""Coverage for the code-server lifecycle manager (services/vscode/manager.py).

The manager decides whether the editor is a container we only talk to, a process
we own, or nothing at all — and builds the argv for the process we own. Both
have sharp edges worth pinning: an unknown CLI flag makes code-server exit
instead of degrade, and a managed instance that ever bound a non-loopback
address would be an unauthenticated shell on the network.
"""
import pytest

from services.vscode.manager import VSCodeManager


@pytest.fixture
def mgr(monkeypatch):
    for var in (
        "ODYSSEUS_VSCODE_ENABLED", "ODYSSEUS_VSCODE_URL", "ODYSSEUS_VSCODE_BIN",
        "ODYSSEUS_VSCODE_PORT", "ODYSSEUS_VSCODE_EXTRA_ARGS", "ODYSSEUS_VSCODE_FOLDER",
        "ODYSSEUS_TICKET_WORKSPACE",
    ):
        monkeypatch.delenv(var, raising=False)
    return VSCodeManager()


# --------------------------------------------------------------------------
# Mode resolution
# --------------------------------------------------------------------------

def test_external_url_wins_over_a_local_binary(mgr, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VSCODE_URL", "http://code-server:8080/")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/code-server")

    # In Docker the sidecar is the editor; spawning a second one inside the app
    # container would fight it for the workspace.
    assert mgr.mode() == "external"
    assert mgr.upstream() == "http://code-server:8080"


def test_managed_when_only_a_binary_is_present(mgr, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/code-server")

    assert mgr.mode() == "managed"
    assert mgr.upstream() == "http://127.0.0.1:8442"


def test_managed_port_is_configurable(mgr, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/code-server")
    monkeypatch.setenv("ODYSSEUS_VSCODE_PORT", "9001")

    assert mgr.upstream() == "http://127.0.0.1:9001"


def test_unavailable_without_url_or_binary(mgr, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr("os.path.isfile", lambda path: False)

    assert mgr.mode() == "unavailable"
    assert mgr.upstream() is None
    assert mgr.install_hint()


def test_disabled_short_circuits_everything(mgr, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VSCODE_ENABLED", "false")
    monkeypatch.setenv("ODYSSEUS_VSCODE_URL", "http://code-server:8080")

    assert mgr.mode() == "disabled"
    assert mgr.upstream() is None


def test_explicit_binary_that_does_not_exist_is_not_silently_replaced(mgr, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VSCODE_BIN", "/opt/nope/code-server")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/code-server")
    monkeypatch.setattr("os.path.isfile", lambda path: False)

    # Falling back to some other install would run a different editor than the
    # operator asked for; reporting "unavailable" says what's actually wrong.
    assert mgr.binary() is None
    assert mgr.mode() == "unavailable"


@pytest.mark.asyncio
async def test_external_mode_never_spawns(mgr, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VSCODE_URL", "http://code-server:8080")
    monkeypatch.setattr(mgr, "_spawn", lambda folder: pytest.fail("spawned someone else's container"))

    async def _unhealthy(force=False):
        return False
    monkeypatch.setattr(mgr, "healthy", _unhealthy)

    ok, error = await mgr.ensure_running()
    assert not ok
    assert "not responding" in error


# --------------------------------------------------------------------------
# argv
# --------------------------------------------------------------------------

def _argv(mgr, monkeypatch, supported=None, folder="/srv/work"):
    monkeypatch.setattr(mgr, "binary", lambda: "/usr/bin/code-server")
    monkeypatch.setattr(mgr, "_supported_flags", lambda: supported if supported is not None else set())
    return mgr._build_argv(folder)


def test_argv_binds_loopback_with_auth_disabled(mgr, monkeypatch):
    argv = _argv(mgr, monkeypatch)

    # --auth none is only defensible because the socket is loopback-only and
    # everything reaching it has already passed the admin gate.
    assert argv[argv.index("--auth") + 1] == "none"
    assert argv[argv.index("--bind-addr") + 1] == "127.0.0.1:8442"


def test_argv_puts_state_under_the_data_dir(mgr, monkeypatch):
    argv = _argv(mgr, monkeypatch)

    assert argv[argv.index("--user-data-dir") + 1].endswith("vscode/user-data")
    assert argv[argv.index("--extensions-dir") + 1].endswith("vscode/extensions")


def test_argv_ends_with_the_folder(mgr, monkeypatch):
    assert _argv(mgr, monkeypatch, folder="/srv/work")[-1] == "/srv/work"


def test_unsupported_optional_flags_are_dropped(mgr, monkeypatch):
    argv = _argv(mgr, monkeypatch, supported={"--auth", "--bind-addr", "--disable-telemetry"})

    # An older build exits on an unknown flag rather than ignoring it, so the
    # feature has to degrade instead of bricking the editor.
    assert "--disable-telemetry" in argv
    assert "--disable-workspace-trust" not in argv


def test_unparseable_help_keeps_the_optional_flags(mgr, monkeypatch):
    argv = _argv(mgr, monkeypatch, supported=set())

    # Empty means --help couldn't be read, not "supports nothing" — dropping the
    # telemetry/update opt-outs there would silently turn them back on.
    assert "--disable-telemetry" in argv
    assert "--disable-update-check" in argv


def test_extra_args_are_appended_before_the_folder(mgr, monkeypatch):
    monkeypatch.setenv("ODYSSEUS_VSCODE_EXTRA_ARGS", "--locale=de --verbose")
    argv = _argv(mgr, monkeypatch, folder="/srv/work")

    assert "--locale=de" in argv and "--verbose" in argv
    assert argv[-1] == "/srv/work"


# --------------------------------------------------------------------------
# Default folder
# --------------------------------------------------------------------------

def test_default_folder_prefers_explicit_env(mgr, monkeypatch, tmp_path):
    monkeypatch.setenv("ODYSSEUS_VSCODE_FOLDER", str(tmp_path))
    assert mgr.default_folder() == str(tmp_path)


def test_default_folder_falls_back_to_the_ticket_workspace(mgr, monkeypatch, tmp_path):
    monkeypatch.setenv("ODYSSEUS_VSCODE_FOLDER", str(tmp_path / "gone"))
    monkeypatch.setenv("ODYSSEUS_TICKET_WORKSPACE", str(tmp_path))

    # A configured-but-missing folder must not become the cold-start target:
    # code-server would open an empty window with no explanation.
    assert mgr.default_folder() == str(tmp_path)


def test_default_folder_is_home_when_nothing_is_configured(mgr):
    import os
    assert mgr.default_folder() == os.path.expanduser("~")
