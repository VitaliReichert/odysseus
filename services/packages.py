# services/packages.py
"""GUI-driven pip package installer — the "Packages" panel in the Brain modal.

This is the native-GUI equivalent of the `ODYSSEUS_EXTRA_PIP_PACKAGES` .env
variable (see setup.py): instead of editing `.env` and restarting the
container, a user can add/remove arbitrary pip install targets (package
names, version specs, or `git+https://...` URLs — including bare GitHub/
GitLab tree URLs, auto-rewritten the same way setup.py does it) straight
from the same "Add" interface already used for Skills.

Two concerns are kept separate:
  - `PackagesManager` — persists the list of packages the user asked us to
    install (name/target, status, timestamps, last error) to
    `data/packages.json` so the registry survives restarts and mirrors what
    `ODYSSEUS_EXTRA_PIP_PACKAGES` would have installed natively.
  - `list_installed_packages()` — a read-only view of *everything* currently
    importable in this interpreter's environment (`pip list --format=json`),
    so users can see what's actually installed, not just what they added
    through this panel (pre-installed requirements.txt deps included).

Installs reuse the exact venv-aware pip invocation setup.py already uses in
production (`_pip_install_target_cmd` / `normalize_pip_target`) so behavior
is identical whether a package was installed via `.env` on container start
or via this GUI at runtime.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from src.constants import PACKAGES_FILE  # noqa: E402

# setup.py already implements venv-aware pip target normalization/argv
# building (used for ODYSSEUS_EXTRA_PIP_PACKAGES on container/native start).
# Reuse it verbatim instead of re-deriving the same logic here.
import setup as _setup  # noqa: E402

INSTALL_TIMEOUT_SECS = 900


def _now() -> float:
    return time.time()


def _load(path: str = PACKAGES_FILE) -> List[dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError, json.JSONDecodeError) as e:
        logger.warning("packages.json unreadable, starting fresh: %s", e)
        return []


def _save(entries: List[dict], path: str = PACKAGES_FILE) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)
    os.replace(tmp, path)


def _display_name(target: str) -> str:
    """Best-effort short name for a pip target, for list/search display.

    'graphify==1.2' -> 'graphify'; 'git+https://github.com/org/repo' -> 'repo'.
    """
    t = (target or "").strip()
    if t.startswith(("git+",)):
        tail = t.rstrip("/").rsplit("/", 1)[-1]
        return tail[:-4] if tail.endswith(".git") else tail
    for sep in ("==", ">=", "<=", "~=", "!=", ">", "<", "[", " "):
        if sep in t:
            t = t.split(sep, 1)[0]
    return t.strip() or target


class PackagesManager:
    """Persisted registry of user-requested pip packages + install/uninstall."""

    def __init__(self, path: str = PACKAGES_FILE):
        self.path = path

    def list(self) -> List[dict]:
        return _load(self.path)

    def _find(self, entries: List[dict], target: str) -> Optional[dict]:
        key = target.strip().lower()
        for e in entries:
            if e.get("target", "").strip().lower() == key:
                return e
        return None

    def add(self, target: str) -> dict:
        """Register + install a pip target. Returns the stored entry.

        Idempotent on the raw target string: re-adding the same target
        re-runs the install (useful for retrying a failed one) and updates
        the existing entry in place rather than duplicating it.
        """
        target = (target or "").strip()
        if not target:
            raise ValueError("Package/URL is required")

        normalized = _setup.normalize_pip_target(target)
        entries = _load(self.path)
        entry = self._find(entries, target)
        if entry is None:
            entry = {
                "target": target,
                "name": _display_name(target),
                "status": "installing",
                "added_at": _now(),
                "updated_at": _now(),
                "error": None,
            }
            entries.append(entry)
        else:
            entry["status"] = "installing"
            entry["updated_at"] = _now()
            entry["error"] = None
        _save(entries, self.path)

        cmd = _setup._pip_install_target_cmd(normalized)
        logger.info("Installing extra package via GUI: %s", " ".join(cmd))
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_SECS,
            )
            if result.returncode == 0:
                entry["status"] = "installed"
                entry["error"] = None
            else:
                entry["status"] = "failed"
                tail = "\n".join(result.stderr.strip().splitlines()[-8:])
                entry["error"] = tail or f"pip exited with code {result.returncode}"
        except subprocess.TimeoutExpired:
            entry["status"] = "failed"
            entry["error"] = f"Install timed out after {INSTALL_TIMEOUT_SECS}s"
        except Exception as e:  # pragma: no cover - defensive
            entry["status"] = "failed"
            entry["error"] = str(e)

        entry["updated_at"] = _now()
        entries = _load(self.path)
        stored = self._find(entries, target)
        if stored is not None:
            stored.update(entry)
        else:
            entries.append(entry)
        _save(entries, self.path)
        return entry

    def remove(self, target: str, uninstall: bool = True) -> bool:
        """Drop `target` from the registry. If `uninstall`, also
        `pip uninstall` it from the environment (best-effort — failures are
        logged, not raised, since the package may be a shared/system dep)."""
        entries = _load(self.path)
        entry = self._find(entries, target)
        if entry is None:
            return False
        entries = [e for e in entries if e is not entry]
        _save(entries, self.path)

        if uninstall:
            pkg_name = entry.get("name") or _display_name(target)
            try:
                subprocess.run(
                    [sys.executable, "-m", "pip", "uninstall", "-y", pkg_name],
                    capture_output=True, text=True, timeout=INSTALL_TIMEOUT_SECS,
                )
            except Exception as e:  # pragma: no cover - best effort
                logger.warning("pip uninstall %s failed (non-fatal): %s", pkg_name, e)
        return True


def list_installed_packages() -> List[Dict[str, str]]:
    """Everything importable in this interpreter's environment right now,
    via `pip list --format=json` (name + version). Read-only — this is the
    "what's actually installed" view, independent of what was added through
    this panel vs. baked into requirements.txt / the base image."""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "list", "--format=json"],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            logger.warning("pip list failed: %s", result.stderr.strip()[-500:])
            return []
        data = json.loads(result.stdout or "[]")
        return sorted(
            [{"name": p.get("name", ""), "version": p.get("version", "")} for p in data],
            key=lambda p: p["name"].lower(),
        )
    except Exception as e:
        logger.warning("pip list failed: %s", e)
        return []
