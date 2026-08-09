# routes/packages_routes.py
"""REST API for the Packages panel (Brain → Add → Packages).

Native-GUI equivalent of the `ODYSSEUS_EXTRA_PIP_PACKAGES` .env variable:
lets an admin install/remove arbitrary pip targets (package names, version
specs, or `git+https://...` URLs) at runtime, and browse everything
currently installed in this interpreter's environment — no .env edit or
container restart required.

URL shape: /api/packages
"""

import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from core.middleware import require_admin
from services.packages import PackagesManager, list_installed_packages

logger = logging.getLogger(__name__)


class PackageAddRequest(BaseModel):
    target: str = Field(..., min_length=1, max_length=500)


def setup_packages_routes(packages_manager: PackagesManager = None) -> APIRouter:
    router = APIRouter(prefix="/api/packages", tags=["packages"])
    manager = packages_manager or PackagesManager()

    @router.get("")
    async def list_packages(request: Request):
        """Packages added through this panel (registry), most recent first."""
        entries = sorted(manager.list(), key=lambda e: e.get("added_at", 0), reverse=True)
        return {"packages": entries}

    @router.get("/installed")
    async def installed_packages(request: Request):
        """Everything importable right now (`pip list`) — read-only view of
        the full environment, not just what was added via this panel."""
        require_admin(request)
        return {"packages": list_installed_packages()}

    @router.post("/add")
    async def add_package(request: Request, body: PackageAddRequest):
        require_admin(request)
        target = body.target.strip()
        if not target:
            raise HTTPException(400, "Package name or URL is required")
        try:
            entry = manager.add(target)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:
            logger.error("Package install failed: %s", e)
            raise HTTPException(500, "Package install failed") from e

        if entry.get("status") == "failed":
            # Still 200 — the package is registered with its error visible,
            # same pattern as a failed extra-package install in setup.py
            # (best-effort, one failure doesn't blow up the request).
            return {"ok": False, "package": entry}
        return {"ok": True, "package": entry}

    @router.delete("/{target:path}")
    async def remove_package(request: Request, target: str):
        require_admin(request)
        removed = manager.remove(target)
        if not removed:
            raise HTTPException(404, "Package not found in registry")
        return {"ok": True}

    return router
