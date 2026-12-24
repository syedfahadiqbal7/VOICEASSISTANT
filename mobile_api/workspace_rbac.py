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


async def _json_object(request: Request, allowed: set[str]) -> dict[str, Any]:
    """Parse a JSON object body, rejecting malformed bodies and unexpected fields."""
    try:
        data = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="A valid JSON object body is required") from error
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="A JSON object body is required")
    if set(data) - allowed:
        raise HTTPException(status_code=400, detail="Request contains unsupported fields")
    return data


def _member_identity(data: dict[str, Any]) -> tuple[str, str]:
    """Validate a target member's OIDC identity from a request body (never in the URL)."""
    issuer = data.get("issuer")
    subject = data.get("subject")
    if not isinstance(issuer, str) or not issuer.startswith("https://") or len(issuer) > 2048:
        raise HTTPException(status_code=400, detail="A member issuer (https OIDC issuer) is required")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 512:
        raise HTTPException(status_code=400, detail="A member subject is required")
    return issuer, subject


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

    @router.post("/identity/workspaces", status_code=201)
    async def create_workspace(request: Request):
        """Create a workspace; the verified caller becomes its sole owner."""
        actor = authenticate_human_request(request)
        data = await _json_object(request, {"name"})
        name = data.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise HTTPException(status_code=400, detail="A workspace name of 1 to 120 characters is required")
        try:
            store = _workspace_store()
            created = await asyncio.to_thread(
                store.create_workspace, issuer=actor.issuer, subject=actor.subject, name=name,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except (WorkspaceAuthorizationError, DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Workspace authorization is unavailable") from error
        response = JSONResponse(created, status_code=201)
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/members", status_code=201)
    async def add_workspace_member(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("workspace.members.manage")),
    ):
        """Add or re-role a workspace member; requires workspace.members.manage."""
        data = await _json_object(request, {"issuer", "subject", "role"})
        member_issuer, member_subject = _member_identity(data)
        role = data.get("role")
        if not isinstance(role, str):
            raise HTTPException(status_code=400, detail="A member role is required")
        try:
            store = _workspace_store()
            await asyncio.to_thread(
                store.add_member, issuer=context.actor.issuer, subject=context.actor.subject,
                workspace_id=context.workspace_id, member_issuer=member_issuer,
                member_subject=member_subject, role=role,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except WorkspaceAuthorizationError as error:
            # The caller is already authorized by the dependency, so this is a data
            # conflict (e.g., an invalid target) rather than a permission failure.
            raise HTTPException(status_code=409, detail="Workspace member update could not be applied") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Workspace authorization is unavailable") from error
        response = JSONResponse(
            {"workspace_id": context.workspace_id,
             "member": {"issuer": member_issuer, "subject": member_subject, "role": role},
             "status": "active"}, status_code=201)
        _no_store(response)
        return response

    @router.delete("/identity/workspaces/{workspace_id}/members")
    async def remove_workspace_member(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("workspace.members.manage")),
    ):
        """Revoke a workspace member; requires workspace.members.manage."""
        data = await _json_object(request, {"issuer", "subject"})
        member_issuer, member_subject = _member_identity(data)
        try:
            store = _workspace_store()
            await asyncio.to_thread(
                store.remove_member, issuer=context.actor.issuer, subject=context.actor.subject,
                workspace_id=context.workspace_id, member_issuer=member_issuer,
                member_subject=member_subject,
            )
        except WorkspaceAuthorizationError as error:
            # e.g., the member is not active, or the last owner cannot be removed.
            raise HTTPException(status_code=409, detail="Workspace member removal could not be applied") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Workspace authorization is unavailable") from error
        response = JSONResponse(
            {"workspace_id": context.workspace_id,
             "removed": {"issuer": member_issuer, "subject": member_subject}})
        _no_store(response)
        return response

    return router
