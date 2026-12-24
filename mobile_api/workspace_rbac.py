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
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from config import BASE_DIR
from agent.data_protection import DataProtectionError
from agent.marketing_campaigns import (
    MarketingAuthorizationError,
    MarketingCampaignStore,
    MarketingError,
    MarketingStateError,
)
from agent.sales_crm import (
    DuplicateCrmRecordError,
    SalesCrmError,
    SalesCrmStore,
    WorkspaceAuthorizationError as CrmAuthorizationError,
)
from mobile_api.human_auth import actor_response, authenticate_human_request
from security.approval_ledger import ApprovalError, ApprovalLedger
from security.scanner_admission import ScannerAdmissionError, ScannerJobService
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


@lru_cache(maxsize=1)
def _approval_ledger() -> ApprovalLedger:
    return ApprovalLedger(Path(BASE_DIR) / "history" / "approval_ledger.json", _workspace_store())


def _scanner_service() -> ScannerJobService | None:
    """The approval-gated scanner service, or None until it is operator-provisioned.

    Scanner execution requires registered scanner definitions and an OS-isolated
    executor; until those are configured the submit route is unavailable (503). It
    never falls open, and this is overridden (not defaulted) once configured.
    """
    return None


def _crm_permission_for(action: str) -> str | None:
    """Map a fine-grained CRM action to the coarse workspace permission it needs."""
    if action.endswith(".read"):
        return "crm.read"
    if action.endswith((".create", ".update", ".delete")):
        return "crm.write"
    return None


@lru_cache(maxsize=1)
def _crm_store() -> SalesCrmStore:
    workspaces = _workspace_store()

    def _authorize(workspace_id: str, actor_id: str, action: str) -> bool:
        permission = _crm_permission_for(action)
        if permission is None:
            return False
        try:
            workspaces.authorize_actor(actor_id=actor_id, workspace_id=workspace_id, permission=permission)
            return True
        except WorkspaceAuthorizationError:
            return False

    return SalesCrmStore(authorize_workspace=_authorize)


def _marketing_permission_for(action: str) -> str | None:
    """Map a fine-grained marketing action to the coarse workspace permission."""
    if action.endswith(".read"):
        return "marketing.read"
    if action.endswith(".send"):
        return "marketing.send"
    if action.endswith((".create", ".update", ".delete", ".cancel")):
        return "marketing.write"
    return None


@lru_cache(maxsize=1)
def _marketing_store() -> MarketingCampaignStore:
    workspaces = _workspace_store()

    def _authorize(workspace_id: str, actor_id: str, action: str) -> bool:
        permission = _marketing_permission_for(action)
        if permission is None:
            return False
        try:
            workspaces.authorize_actor(actor_id=actor_id, workspace_id=workspace_id, permission=permission)
            return True
        except WorkspaceAuthorizationError:
            return False

    return MarketingCampaignStore(authorize_workspace=_authorize)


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

    # ---- Multi-person approvals ---------------------------------------------

    @router.post("/identity/workspaces/{workspace_id}/approvals", status_code=201)
    async def create_approval_request(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("workspace.read")),
    ):
        """Open a multi-person approval request for a sensitive action.

        Any member may open one, but the ledger authorizes the requester for the
        action's own required_permission, so a request can only be raised for an
        action the requester is itself allowed to perform.
        """
        data = await _json_object(
            request, {"action", "target", "required_permission", "required_approvals", "ttl_seconds"})
        action, target, permission = data.get("action"), data.get("target"), data.get("required_permission")
        if not all(isinstance(value, str) and value for value in (action, target, permission)):
            raise HTTPException(status_code=400,
                detail="action, target, and required_permission are required non-empty strings")
        optional = {key: data[key] for key in ("required_approvals", "ttl_seconds") if key in data}
        try:
            ledger = _approval_ledger()
            created = await asyncio.to_thread(
                ledger.create_request, issuer=context.actor.issuer, subject=context.actor.subject,
                workspace_id=context.workspace_id, action=action, target=target,
                required_permission=permission, **optional,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except ApprovalError as error:
            raise HTTPException(status_code=403, detail="Not authorized to request this action") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Approval ledger is unavailable") from error
        response = JSONResponse(created, status_code=201)
        _no_store(response)
        return response

    @router.get("/identity/workspaces/{workspace_id}/approvals")
    async def list_approval_requests(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("security.approvals.read")),
    ):
        """List this workspace's approval requests; requires security.approvals.read."""
        state = request.query_params.get("state")
        try:
            ledger = _approval_ledger()
            records = await asyncio.to_thread(
                ledger.list_requests, issuer=context.actor.issuer, subject=context.actor.subject,
                workspace_id=context.workspace_id, state=state,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except ApprovalError as error:
            raise HTTPException(status_code=403, detail="Approval access denied") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Approval ledger is unavailable") from error
        response = JSONResponse({"workspace_id": context.workspace_id, "approvals": records})
        _no_store(response)
        return response

    @router.get("/identity/workspaces/{workspace_id}/approvals/{request_id}")
    async def get_approval_request(
        request_id: str,
        context: WorkspaceContext = Depends(require_workspace_permission("security.approvals.read")),
    ):
        """Read one approval request; requires security.approvals.read."""
        try:
            ledger = _approval_ledger()
            record = await asyncio.to_thread(
                ledger.get_request, issuer=context.actor.issuer, subject=context.actor.subject,
                request_id=request_id,
            )
        except ApprovalError as error:
            raise HTTPException(status_code=404, detail="Approval request not found") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Approval ledger is unavailable") from error
        response = JSONResponse(record)
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/approvals/{request_id}/decision")
    async def decide_approval_request(
        request: Request,
        request_id: str,
        context: WorkspaceContext = Depends(require_workspace_permission("security.approvals.decide")),
    ):
        """Approve or reject a request; requires security.approvals.decide.

        The ledger forbids a requester from deciding their own request and any
        approver from deciding twice.
        """
        data = await _json_object(request, {"decision", "comment"})
        decision = data.get("decision")
        comment = data.get("comment", "")
        if not isinstance(decision, str):
            raise HTTPException(status_code=400, detail="A decision of approve or reject is required")
        if not isinstance(comment, str):
            raise HTTPException(status_code=400, detail="comment must be a string")
        try:
            ledger = _approval_ledger()
            record = await asyncio.to_thread(
                ledger.decide, issuer=context.actor.issuer, subject=context.actor.subject,
                request_id=request_id, decision=decision, comment=comment,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except ApprovalError as error:
            raise HTTPException(status_code=409, detail="Approval decision could not be applied") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Approval ledger is unavailable") from error
        response = JSONResponse(record)
        _no_store(response)
        return response

    # ---- Approval-gated sensitive write: scanner job admission --------------

    @router.post("/identity/workspaces/{workspace_id}/scanner/jobs", status_code=201)
    async def submit_scanner_job(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("scanner.jobs.submit")),
    ):
        """Enqueue a scanner job; requires scanner.jobs.submit and consumes an approval.

        The service consumes a fully approved, scope-bound, one-time approval before
        the job is queued, so an unapproved scan can never be admitted.
        """
        service = _scanner_service()
        if service is None:
            raise HTTPException(status_code=503, detail="Scanner admission is not configured")
        data = await _json_object(request, {"scanner_id", "target", "approval_id"})
        scanner_id, target, approval_id = data.get("scanner_id"), data.get("target"), data.get("approval_id")
        if not all(isinstance(value, str) and value for value in (scanner_id, target, approval_id)):
            raise HTTPException(status_code=400,
                detail="scanner_id, target, and approval_id are required non-empty strings")
        try:
            job = await asyncio.to_thread(
                service.submit, issuer=context.actor.issuer, subject=context.actor.subject,
                workspace_id=context.workspace_id, scanner_id=scanner_id,
                target=target, approval_id=approval_id,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except ApprovalError as error:
            raise HTTPException(status_code=409,
                detail="A valid, fully approved, unused approval is required for this scan") from error
        except (ScannerAdmissionError, DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Scanner admission is unavailable") from error
        response = JSONResponse(job, status_code=201)
        _no_store(response)
        return response

    @router.get("/identity/workspaces/{workspace_id}/scanner/jobs/{job_id}")
    async def get_scanner_job(
        job_id: str,
        context: WorkspaceContext = Depends(require_workspace_permission("scanner.jobs.read")),
    ):
        """Read a scanner job's status; requires scanner.jobs.read."""
        service = _scanner_service()
        if service is None:
            raise HTTPException(status_code=503, detail="Scanner admission is not configured")
        try:
            job = await asyncio.to_thread(
                service.get_job, issuer=context.actor.issuer, subject=context.actor.subject, job_id=job_id,
            )
        except ScannerAdmissionError as error:
            raise HTTPException(status_code=404, detail="Scanner job not found") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Scanner admission is unavailable") from error
        response = JSONResponse(job)
        _no_store(response)
        return response

    # ---- CRM (workspace-scoped, crm.read / crm.write) -----------------------

    async def _crm_call(func, **kwargs):
        try:
            return await asyncio.to_thread(func, **kwargs)
        except CrmAuthorizationError as error:
            raise HTTPException(status_code=403, detail="CRM permission denied") from error
        except DuplicateCrmRecordError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail="CRM record not found") from error
        except (SalesCrmError, DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="CRM store is unavailable") from error

    @router.get("/identity/workspaces/{workspace_id}/crm/{entity}")
    async def list_crm_records(
        entity: str,
        context: WorkspaceContext = Depends(require_workspace_permission("crm.read")),
    ):
        """List a CRM entity (companies, contacts, leads); requires crm.read."""
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        records = await _crm_call(_crm_store().list_records,
            workspace_id=context.workspace_id, actor_id=actor_id, entity=entity)
        response = JSONResponse({"workspace_id": context.workspace_id, "entity": entity, "records": records})
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/crm/companies", status_code=201)
    async def create_crm_company(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("crm.write")),
    ):
        """Create a CRM company; requires crm.write."""
        data = await _json_object(request, {"name", "domain", "source", "external_ids"})
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _crm_call(_crm_store().create_company,
            workspace_id=context.workspace_id, actor_id=actor_id,
            name=data.get("name"), domain=data.get("domain", ""),
            source=data.get("source", "manual"), external_ids=data.get("external_ids"))
        response = JSONResponse(record, status_code=201)
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/crm/contacts", status_code=201)
    async def create_crm_contact(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("crm.write")),
    ):
        """Create a CRM contact; requires crm.write."""
        data = await _json_object(request,
            {"email", "first_name", "last_name", "company_id", "title", "source", "external_ids"})
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _crm_call(_crm_store().create_contact,
            workspace_id=context.workspace_id, actor_id=actor_id,
            email=data.get("email"), first_name=data.get("first_name", ""),
            last_name=data.get("last_name", ""), company_id=data.get("company_id", ""),
            title=data.get("title", ""), source=data.get("source", "manual"),
            external_ids=data.get("external_ids"))
        response = JSONResponse(record, status_code=201)
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/crm/leads", status_code=201)
    async def create_crm_lead(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("crm.write")),
    ):
        """Create a CRM lead; requires crm.write."""
        data = await _json_object(request,
            {"contact_id", "source", "status", "qualification", "external_ids"})
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _crm_call(_crm_store().create_lead,
            workspace_id=context.workspace_id, actor_id=actor_id,
            contact_id=data.get("contact_id", ""), source=data.get("source", "manual"),
            status=data.get("status", "new"), qualification=data.get("qualification"),
            external_ids=data.get("external_ids"))
        response = JSONResponse(record, status_code=201)
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/crm/leads/{lead_id}/qualification")
    async def update_crm_lead_qualification(
        request: Request,
        lead_id: str,
        context: WorkspaceContext = Depends(require_workspace_permission("crm.write")),
    ):
        """Update a lead's qualification and re-score it; requires crm.write."""
        data = await _json_object(request, {"qualification"})
        qualification = data.get("qualification")
        if not isinstance(qualification, dict):
            raise HTTPException(status_code=400, detail="A qualification object is required")
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _crm_call(_crm_store().update_lead_qualification,
            workspace_id=context.workspace_id, actor_id=actor_id,
            lead_id=lead_id, qualification=qualification)
        response = JSONResponse(record)
        _no_store(response)
        return response

    # ---- Security audit feed (security.approvals.read) ----------------------

    @router.get("/identity/workspaces/{workspace_id}/audit")
    async def read_workspace_audit(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("security.approvals.read")),
    ):
        """Read the workspace security audit: membership/lifecycle events and
        approval requests. Admin-gated (security.approvals.read)."""
        limit_raw = request.query_params.get("limit")
        try:
            limit = int(limit_raw) if limit_raw is not None else 200
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=400, detail="limit must be an integer") from error
        try:
            store = _workspace_store()
            ledger = _approval_ledger()
            membership = await asyncio.to_thread(
                store.list_audit, issuer=context.actor.issuer, subject=context.actor.subject,
                workspace_id=context.workspace_id, limit=limit)
            approvals = await asyncio.to_thread(
                ledger.list_requests, issuer=context.actor.issuer, subject=context.actor.subject,
                workspace_id=context.workspace_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except (WorkspaceAuthorizationError, ApprovalError) as error:
            raise HTTPException(status_code=403, detail="Audit access denied") from error
        except (DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Audit log is unavailable") from error
        response = JSONResponse({"workspace_id": context.workspace_id,
                                 "membership_events": membership, "approval_requests": approvals})
        _no_store(response)
        return response

    # ---- Marketing campaigns (marketing.read / write / send) ----------------

    async def _marketing_call(func, **kwargs):
        try:
            return await asyncio.to_thread(func, **kwargs)
        except MarketingAuthorizationError as error:
            raise HTTPException(status_code=403, detail="Marketing permission denied") from error
        except MarketingStateError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail="Marketing campaign not found") from error
        except (MarketingError, DataProtectionError, OSError) as error:
            raise HTTPException(status_code=503, detail="Marketing store is unavailable") from error

    @router.get("/identity/workspaces/{workspace_id}/marketing/campaigns")
    async def list_marketing_campaigns(
        context: WorkspaceContext = Depends(require_workspace_permission("marketing.read")),
    ):
        """List marketing campaigns; requires marketing.read."""
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        records = await _marketing_call(_marketing_store().list_campaigns,
            workspace_id=context.workspace_id, actor_id=actor_id)
        response = JSONResponse({"workspace_id": context.workspace_id, "campaigns": records})
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/marketing/campaigns", status_code=201)
    async def create_marketing_campaign(
        request: Request,
        context: WorkspaceContext = Depends(require_workspace_permission("marketing.write")),
    ):
        """Create a draft campaign; requires marketing.write."""
        data = await _json_object(request, {"name", "channel", "subject", "body"})
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _marketing_call(_marketing_store().create_campaign,
            workspace_id=context.workspace_id, actor_id=actor_id,
            name=data.get("name"), channel=data.get("channel", "email"),
            subject=data.get("subject", ""), body=data.get("body", ""))
        response = JSONResponse(record, status_code=201)
        _no_store(response)
        return response

    @router.get("/identity/workspaces/{workspace_id}/marketing/campaigns/{campaign_id}")
    async def get_marketing_campaign(
        campaign_id: str,
        context: WorkspaceContext = Depends(require_workspace_permission("marketing.read")),
    ):
        """Read one campaign; requires marketing.read."""
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _marketing_call(_marketing_store().get_campaign,
            workspace_id=context.workspace_id, actor_id=actor_id, campaign_id=campaign_id)
        response = JSONResponse(record)
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/marketing/campaigns/{campaign_id}/content")
    async def update_marketing_campaign(
        request: Request,
        campaign_id: str,
        context: WorkspaceContext = Depends(require_workspace_permission("marketing.write")),
    ):
        """Edit a draft campaign's content; requires marketing.write."""
        data = await _json_object(request, {"name", "subject", "body"})
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _marketing_call(_marketing_store().update_campaign,
            workspace_id=context.workspace_id, actor_id=actor_id, campaign_id=campaign_id,
            name=data.get("name"), subject=data.get("subject"), body=data.get("body"))
        response = JSONResponse(record)
        _no_store(response)
        return response

    @router.post("/identity/workspaces/{workspace_id}/marketing/campaigns/{campaign_id}/send")
    async def send_marketing_campaign(
        campaign_id: str,
        context: WorkspaceContext = Depends(require_workspace_permission("marketing.send")),
    ):
        """Record an authorized dispatch of a draft campaign; requires marketing.send.

        This marks the campaign sent in the local store only; no external email or
        provider delivery is performed or implied here.
        """
        actor_id = WorkspaceAuthorizationStore.actor_id(context.actor.issuer, context.actor.subject)
        record = await _marketing_call(_marketing_store().send_campaign,
            workspace_id=context.workspace_id, actor_id=actor_id, campaign_id=campaign_id)
        response = JSONResponse(record)
        _no_store(response)
        return response

    return router
