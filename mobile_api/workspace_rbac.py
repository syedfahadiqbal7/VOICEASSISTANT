"""Reusable workspace RBAC enforcement for human-identity API routes.

A protected route depends on `require_workspace_permission(permission)`, which
authenticates the Bearer human identity, then resolves workspace membership and
role from the encrypted WorkspaceAuthorizationStore — never from token claims.
Deny-by-default: missing workspace, absent/revoked membership, or an insufficient
role all return a uniform 403 so a caller cannot enumerate workspaces it cannot
access. Storage/configuration failures fail closed with 503.

These are Bearer-authenticated read endpoints. Bearer credentials are not sent by
browsers cross-site, so no CSRF/origin check is required (unlike the cookie-based
OIDC browser-session routes).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from agent.data_protection import DataProtectionError
from mobile_api.human_auth import actor_response, authenticate_human_request
from security.workspace_authorization import (
    WorkspaceAuthorizationError,
    WorkspaceAuthorizationStore,
)


@dataclass(frozen=True)
class WorkspaceContext:
    """The verified actor plus the workspace a request was authorized against."""
    actor: Any
    workspace_id: str


@lru_cache(maxsize=1)
def _workspace_store() -> WorkspaceAuthorizationStore:
    return WorkspaceAuthorizationStore()


def _no_store(response: JSONResponse) -> None:
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"


def require_workspace_permission(permission: str) -> Callable[[Request], WorkspaceContext]:
    """Build a FastAPI dependency that enforces one workspace permission.

    The workspace is taken from the route's `workspace_id` path parameter. The human
    identity is verified first (401 on failure); workspace membership and role are
    then checked in the encrypted authorization store (403 on any denial, 503 if the
    store is unavailable).
    """
    def dependency(request: Request) -> WorkspaceContext:
        actor = authenticate_human_request(request)
        workspace_id = request.path_params.get("workspace_id")
        if not isinstance(workspace_id, str) or not workspace_id:
            raise HTTPException(status_code=422, detail="A workspace_id path parameter is required")
        try:
            store = _workspace_store()
            store.authorize(
                issuer=actor.issuer, subject=actor.subject,
                workspace_id=workspace_id, permission=permission,
            )
        except WorkspaceAuthorizationError as error:
            # Uniform denial: do not reveal whether the workspace exists or whether the
            # caller is a member, only that the permission is not granted.
            raise HTTPException(status_code=403, detail="Workspace permission denied") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Workspace authorization is unavailable") from error
        return WorkspaceContext(actor=actor, workspace_id=workspace_id)

    return dependency


def create_workspace_router() -> APIRouter:
    router = APIRouter()

    @router.get("/identity/workspaces")
    async def list_my_workspaces(request: Request):
        """List the active workspace memberships of the verified caller only."""
        actor = authenticate_human_request(request)
        try:
            store = _workspace_store()
            workspaces = await asyncio.to_thread(
                store.list_workspaces, issuer=actor.issuer, subject=actor.subject,
            )
        except (WorkspaceAuthorizationError, DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Workspace authorization is unavailable") from error
        response = JSONResponse({"actor": actor_response(actor), "workspaces": workspaces})
        _no_store(response)
        return response

    @router.get("/identity/workspaces/{workspace_id}/members")
    async def list_workspace_members(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("workspace.members.read")),
    ):
        """List workspace members; requires the workspace.members.read permission."""
        try:
            store = _workspace_store()
            members = await asyncio.to_thread(
                store.list_members, issuer=context.actor.issuer,
                subject=context.actor.subject, workspace_id=context.workspace_id,
            )
        except WorkspaceAuthorizationError as error:
            raise HTTPException(status_code=403, detail="Workspace permission denied") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Workspace authorization is unavailable") from error
        response = JSONResponse({"workspace_id": context.workspace_id, "members": members})
        _no_store(response)
        return response

    return router
