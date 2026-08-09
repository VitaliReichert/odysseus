# tests/test_setup_extra_pip_packages.py
"""Coverage for setup.py's pip-target helpers (normalize_pip_target,
_pip_install_target_cmd).

These used to also back a .env-only ODYSSEUS_EXTRA_PIP_PACKAGES install step
(parse_extra_packages / install_extra_packages), which has been replaced by
the native GUI "Packages" panel (Brain -> Add -> Packages, see
routes/packages_routes.py + services/packages.py). The two helpers below are
kept in setup.py and now shared with services/packages.py instead of being
duplicated — this file's name is kept for history/diff-friendliness.
"""
import importlib.util
from pathlib import Path

import pytest


def _load_setup_module():
    spec = importlib.util.spec_from_file_location("odysseus_setup_under_test_extra_pkgs", Path("setup.py"))
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def setup_module():
    return _load_setup_module()


def test_normalize_pip_target_rewrites_bare_github_url(setup_module):
    assert (
        setup_module.normalize_pip_target("https://github.com/Graphify-Labs/graphify")
        == "git+https://github.com/Graphify-Labs/graphify"
    )


def test_normalize_pip_target_rewrites_bare_gitlab_url(setup_module):
    assert (
        setup_module.normalize_pip_target("https://gitlab.com/some/repo")
        == "git+https://gitlab.com/some/repo"
    )


def test_normalize_pip_target_leaves_git_prefixed_url_untouched(setup_module):
    url = "git+https://github.com/Graphify-Labs/graphify"
    assert setup_module.normalize_pip_target(url) == url


@pytest.mark.parametrize("target", ["graphify", "requests==2.31.0", "package>=1,<2"])
def test_normalize_pip_target_leaves_plain_specs_untouched(setup_module, target):
    assert setup_module.normalize_pip_target(target) == target


def test_pip_install_target_cmd_uses_user_flag_outside_venv(setup_module, monkeypatch):
    monkeypatch.setattr(setup_module.sys, "prefix", "/usr/local")
    monkeypatch.setattr(setup_module.sys, "base_prefix", "/usr/local")
    cmd = setup_module._pip_install_target_cmd("graphify")
    assert cmd[-2:] == ["--user", "graphify"]


def test_pip_install_target_cmd_drops_user_flag_inside_venv(setup_module, monkeypatch):
    # pip rejects --user inside a virtualenv ("User site-packages are not
    # visible in this virtualenv") — sys.prefix != sys.base_prefix is exactly
    # how the project's Cookbook install helper (routes/cookbook_helpers.py)
    # detects this, so mirror that check here.
    monkeypatch.setattr(setup_module.sys, "prefix", "/app/venv")
    monkeypatch.setattr(setup_module.sys, "base_prefix", "/usr/local")
    cmd = setup_module._pip_install_target_cmd("graphify")
    assert "--user" not in cmd
    assert cmd[-1] == "graphify"
