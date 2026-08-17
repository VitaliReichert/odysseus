"""Regressions for the admin Shell panel: real bash on POSIX + sudo/apt UI text.

The panel used to run through /bin/sh (dash on the Debian image), so bash-only
syntax failed, and its copy told the user that sudo/apt-get was impossible.
"""

from pathlib import Path

import pytest

import routes.shell_routes as shell_routes
from core.platform_compat import find_bash

ROOT = Path(__file__).resolve().parents[1]
SHELL_JS = ROOT / "static" / "js" / "shell.js"


def _skip_unless_posix_bash():
    if shell_routes.IS_WINDOWS:
        pytest.skip("POSIX-only: Windows uses its own shell selection path")
    if find_bash() is None:
        pytest.skip("no bash available on this machine")


async def test_posix_shell_execution_uses_bash():
    _skip_unless_posix_bash()

    result = await shell_routes._exec_shell('echo "${BASH_VERSION:-none}"', timeout=30)

    assert result["exit_code"] == 0
    # dash expands ${BASH_VERSION} to an empty string, bash to its version.
    assert result["stdout"].strip() not in ("", "none")


async def test_bash_only_syntax_works():
    _skip_unless_posix_bash()

    result = await shell_routes._exec_shell("[[ 1 == 1 ]] && echo bashok", timeout=30)

    assert result["exit_code"] == 0
    assert "bashok" in result["stdout"]


def test_shell_panel_ui_advertises_sudo_and_long_timeout():
    text = SHELL_JS.read_text(encoding="utf-8")

    assert "there is no sudo" not in text
    assert "not root" not in text
    assert "sudo apt-get update" in text
    assert "timeout: 1800" in text
