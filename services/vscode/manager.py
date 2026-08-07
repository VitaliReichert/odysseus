"""code-server lifecycle + upstream resolution for the browser-VS-Code panel.

Odysseus embeds a real VS Code (Coder's `code-server`) in an iframe and proxies
it same-origin under /vscode (see routes/vscode_routes.py). This module owns the
question "where does that VS Code actually live, and is it up?", in two modes:

  external  — ODYSSEUS_VSCODE_URL points at a code-server we do NOT own, i.e.
              the docker-compose `code-server` sidecar. We only health-check it;
              start/stop belong to the container runtime.
  managed   — no URL configured, but a `code-server` binary exists on this host
              (native launcher.py runs). We spawn it on loopback and own its
              lifetime, the way the cookbook owns its serve engines.

Anything else is `unavailable` and the UI shows install instructions instead of
an editor.

SECURITY: the managed process runs with `--auth none` and binds loopback only.
code-server is a full IDE with an integrated terminal — reaching it is
equivalent to shell access as the Odysseus user. It is never exposed directly;
the only route to it is the admin-gated proxy. The sidecar likewise publishes no
host port, it is reachable on the compose network only.
"""
import asyncio
import logging
import os
import shutil
import subprocess
import sys
import time
from typing import Optional

import httpx

from core.platform_compat import IS_WINDOWS, kill_process_tree
from src.constants import VSCODE_DIR

logger = logging.getLogger(__name__)

# Loopback port for the managed process. 8442 sits outside the app's own range
# and away from code-server's own 8080 default (which commonly collides with a
# user's other services).
DEFAULT_PORT = 8442
# How long a cold `code-server` start may take before we call it failed. First
# launch extracts/compiles nothing but does warm a large user-data dir, and a
# slow disk (or a Steam Deck on battery) can genuinely need >10s.
START_TIMEOUT_S = 45.0
# Health probes are on the request path (every proxy call may trigger one), so
# they stay short and are cached for _HEALTH_TTL_S.
_HEALTH_TIMEOUT_S = 2.0
_HEALTH_TTL_S = 5.0

# Optional flags we pass only when this code-server build advertises them in
# --help. code-server exits on an unknown flag, so a version that predates one
# of these would otherwise be bricked by the feature rather than degraded.
_OPTIONAL_FLAGS = (
    "--disable-telemetry",
    "--disable-update-check",
    "--disable-workspace-trust",
    "--disable-getting-started-override",
)


def _env_flag(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _port() -> int:
    try:
        return int((os.getenv("ODYSSEUS_VSCODE_PORT") or "").strip() or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT


def _binary_candidates() -> list[str]:
    """Where code-server installs itself, beyond what PATH reports.

    The official install script drops it in ~/.local/bin (with the real entry
    point under ~/.local/lib/code-server-*/bin), and uvicorn started from a
    desktop launcher or a systemd unit often has a PATH that misses it.
    """
    home = os.path.expanduser("~")
    out: list[str] = []
    if IS_WINDOWS:
        appdata = os.getenv("APPDATA") or os.path.join(home, "AppData", "Roaming")
        out += [
            os.path.join(appdata, "npm", "code-server.cmd"),
            os.path.join(home, "AppData", "Local", "Programs", "code-server", "bin", "code-server.cmd"),
        ]
    else:
        out += [
            os.path.join(home, ".local", "bin", "code-server"),
            "/usr/bin/code-server",
            "/usr/local/bin/code-server",
            "/opt/code-server/bin/code-server",
            # Homebrew (Apple Silicon and Intel prefixes).
            "/opt/homebrew/bin/code-server",
        ]
    return out


class VSCodeManager:
    """Singleton owning the code-server upstream. Safe to import at module top."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._lock = asyncio.Lock()
        self._last_health_ok = 0.0
        self._last_error: str = ""
        self._flag_cache: Optional[set[str]] = None
        self._log_path = os.path.join(VSCODE_DIR, "code-server.log")

    # -- configuration -----------------------------------------------------

    @property
    def enabled(self) -> bool:
        return _env_flag("ODYSSEUS_VSCODE_ENABLED", True)

    def external_url(self) -> str:
        """Upstream base URL of a code-server we don't manage (the sidecar)."""
        return (os.getenv("ODYSSEUS_VSCODE_URL") or "").strip().rstrip("/")

    def binary(self) -> Optional[str]:
        """Path to a usable code-server binary, or None."""
        explicit = (os.getenv("ODYSSEUS_VSCODE_BIN") or "").strip()
        if explicit:
            # An explicit path is a deliberate choice — honour it even if it is
            # currently missing, so status() can say *that* rather than
            # silently falling back to some other install.
            return explicit if os.path.isfile(explicit) else None
        found = shutil.which("code-server")
        if found:
            return found
        for cand in _binary_candidates():
            if os.path.isfile(cand):
                return cand
        return None

    def mode(self) -> str:
        """'external' | 'managed' | 'unavailable' | 'disabled'."""
        if not self.enabled:
            return "disabled"
        if self.external_url():
            return "external"
        return "managed" if self.binary() else "unavailable"

    def upstream(self) -> Optional[str]:
        """Base URL the proxy forwards to, regardless of who owns the process."""
        mode = self.mode()
        if mode == "external":
            return self.external_url()
        if mode == "managed":
            return f"http://127.0.0.1:{_port()}"
        return None

    def default_folder(self) -> str:
        """Folder the editor opens when the caller names none.

        Matches the ticket-AI workspace so "open VS Code" lands on the same code
        the agents write, in both the container and a native run.
        """
        for env in ("ODYSSEUS_VSCODE_FOLDER", "ODYSSEUS_TICKET_WORKSPACE"):
            val = (os.getenv(env) or "").strip()
            if val and os.path.isdir(val):
                return val
        return os.path.expanduser("~")

    # -- health ------------------------------------------------------------

    async def healthy(self, force: bool = False) -> bool:
        """True when the upstream answers /healthz. Cached for a few seconds."""
        base = self.upstream()
        if not base:
            return False
        if not force and (time.monotonic() - self._last_health_ok) < _HEALTH_TTL_S:
            return True
        try:
            async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT_S, trust_env=False) as client:
                resp = await client.get(f"{base}/healthz")
            if resp.status_code < 500:
                self._last_health_ok = time.monotonic()
                return True
            return False
        except Exception:
            return False

    # -- lifecycle ---------------------------------------------------------

    def _supported_flags(self) -> set[str]:
        """Flags this code-server build accepts, parsed once from --help."""
        if self._flag_cache is not None:
            return self._flag_cache
        binary = self.binary()
        if not binary:
            return set()
        try:
            out = subprocess.run(
                self._argv_prefix(binary) + ["--help"],
                capture_output=True, text=True, timeout=20,
            )
            text = (out.stdout or "") + (out.stderr or "")
        except Exception as exc:
            logger.debug("code-server --help failed", exc_info=exc)
            text = ""
        self._flag_cache = {tok for tok in text.replace(",", " ").split() if tok.startswith("--")}
        return self._flag_cache

    @staticmethod
    def _argv_prefix(binary: str) -> list[str]:
        """Windows can't CreateProcess a .cmd/.bat shim directly — go via cmd."""
        if IS_WINDOWS and binary.lower().endswith((".cmd", ".bat")):
            return [os.environ.get("COMSPEC", "cmd.exe"), "/c", binary]
        return [binary]

    def _build_argv(self, folder: str) -> list[str]:
        binary = self.binary()
        if not binary:
            raise RuntimeError("code-server binary not found")
        argv = self._argv_prefix(binary) + [
            "--auth", "none",
            "--bind-addr", f"127.0.0.1:{_port()}",
            "--user-data-dir", os.path.join(VSCODE_DIR, "user-data"),
            "--extensions-dir", os.path.join(VSCODE_DIR, "extensions"),
        ]
        supported = self._supported_flags()
        # An empty set means --help couldn't be parsed; pass the optional flags
        # anyway rather than silently dropping telemetry/update opt-outs.
        for flag in _OPTIONAL_FLAGS:
            if not supported or flag in supported:
                argv.append(flag)
        extra = (os.getenv("ODYSSEUS_VSCODE_EXTRA_ARGS") or "").strip()
        if extra:
            import shlex
            argv += shlex.split(extra, posix=not IS_WINDOWS)
        if folder:
            argv.append(folder)
        return argv

    def running(self) -> bool:
        return bool(self._proc and self._proc.poll() is None)

    async def ensure_running(self, folder: str = "") -> tuple[bool, str]:
        """Make the upstream reachable. Returns (ok, error).

        In external mode this only probes; we never start someone else's
        container. In managed mode it spawns the process if needed and waits for
        /healthz.
        """
        if not self.enabled:
            return False, "VS Code integration is disabled (ODYSSEUS_VSCODE_ENABLED=0)"
        mode = self.mode()
        if mode == "unavailable":
            return False, "code-server is not installed"
        if mode == "external":
            ok = await self.healthy()
            return ok, "" if ok else f"code-server at {self.external_url()} is not responding"

        # Fast path, deliberately outside the lock: loading the workbench fires
        # hundreds of asset requests that each land here, and serialising them
        # behind a lock held across a health probe would stall the whole page.
        if self.running() and await self.healthy():
            return True, ""

        async with self._lock:
            if self.running() and await self.healthy():
                return True, ""
            if not self.running():
                try:
                    self._spawn(folder or self.default_folder())
                except Exception as exc:
                    self._last_error = str(exc)
                    logger.warning("Failed to start code-server", exc_info=exc)
                    return False, f"Failed to start code-server: {exc}"
            ok = await self._wait_healthy()
            if not ok:
                # A process that came up but never served is worse than none —
                # tear it down so the next attempt starts clean instead of
                # racing a half-dead one.
                detail = self._tail_log()
                self.stop()
                self._last_error = detail or "code-server did not become ready"
                return False, self._last_error
            self._last_error = ""
            return True, ""

    def _spawn(self, folder: str) -> None:
        os.makedirs(VSCODE_DIR, exist_ok=True)
        argv = self._build_argv(folder)
        log = open(self._log_path, "ab", buffering=0)
        env = dict(os.environ)
        # code-server reads ~/.config/code-server/config.yaml and would
        # re-introduce its own password/bind-addr on top of our flags. Point it
        # at our own dir so the embedded instance is configured only from here.
        env["CODE_SERVER_CONFIG"] = os.path.join(VSCODE_DIR, "config.yaml")
        env.setdefault("SERVICE_URL", "https://open-vsx.org/vscode/gallery")
        env.setdefault("ITEM_URL", "https://open-vsx.org/vscode/item")
        kwargs: dict = {"stdout": log, "stderr": log, "stdin": subprocess.DEVNULL, "env": env}
        if IS_WINDOWS:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            # Own process group: code-server spawns extension-host children, and
            # kill_process_tree needs them to go with it.
            kwargs["start_new_session"] = True
        logger.info("Starting code-server on 127.0.0.1:%s (folder=%s)", _port(), folder)
        self._proc = subprocess.Popen(argv, **kwargs)

    async def _wait_healthy(self) -> bool:
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self._proc and self._proc.poll() is not None:
                return False   # exited during startup — don't wait out the timeout
            if await self.healthy(force=True):
                return True
            await asyncio.sleep(0.4)
        return False

    def _tail_log(self, lines: int = 12) -> str:
        try:
            with open(self._log_path, "rb") as fh:
                tail = fh.read()[-8000:].decode("utf-8", "replace")
            return "\n".join(tail.strip().splitlines()[-lines:])
        except OSError:
            return ""

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        self._last_health_ok = 0.0
        if not proc:
            return
        try:
            if proc.poll() is None:
                kill_process_tree(proc.pid)
        except Exception as exc:
            logger.debug("code-server shutdown failed", exc_info=exc)

    # -- reporting ---------------------------------------------------------

    def install_hint(self) -> str:
        if IS_WINDOWS:
            return "npm install -g code-server   (or: winget install Coder.code-server)"
        if sys.platform == "darwin":
            return "brew install code-server   (or: curl -fsSL https://code-server.dev/install.sh | sh)"
        return "curl -fsSL https://code-server.dev/install.sh | sh"

    async def status(self) -> dict:
        mode = self.mode()
        binary = self.binary() if mode != "external" else None
        ready = await self.healthy(force=True) if mode in ("external", "managed") else False
        return {
            "enabled": self.enabled,
            "mode": mode,
            "ready": ready,
            "running": self.running(),
            "upstream": self.upstream(),
            "binary": binary,
            "port": _port() if mode == "managed" else None,
            "default_folder": self.default_folder(),
            "error": self._last_error,
            "install_hint": self.install_hint() if mode == "unavailable" else "",
            # Extensions come from Open VSX, not Microsoft's marketplace — the MS
            # one is licensed for MS products only. Surfaced so the UI can say so
            # instead of leaving users hunting for a missing extension.
            "marketplace": "open-vsx",
        }


manager = VSCodeManager()
