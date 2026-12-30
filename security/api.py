"""Optional OIDC-protected HTTP API for the on-prem Security workspace."""
from __future__ import annotations

from datetime import datetime
from fastapi import APIRouter, HTTPException, Request

from security.control_plane import AdmissionDenied, AuthorizationDenied, SecurityControlPlane
from security.evidence_store import EvidenceStore
from security.oidc_identity import IdentityError, KeycloakOIDCVerifier, WorkerPrincipal
from security.scan_scope import AuthorizedScanScope


def _require_tls(request: Request) -> None:
    if request.url.scheme.lower() != "https":
        raise HTTPException(status_code=400, detail="Security workspace API requires HTTPS")


def _bearer(request: Request) -> str:
    value = request.headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Bearer authentication is required")
    return token


def _scope(payload: dict, subject: str) -> AuthorizedScanScope:
    allowed = {
        "workspace_id", "engagement_id", "authorization_reference", "starts_at",
        "expires_at", "allowed_scan_types", "allowed_domains", "allowed_networks",
        "repository_roots", "allow_production",
    }
    if not isinstance(payload, dict) or set(payload) - allowed or allowed - set(payload):
        raise ValueError("Authorization scope fields are incomplete or unsupported")
    return AuthorizedScanScope(
        workspace_id=payload["workspace_id"], engagement_id=payload["engagement_id"],
        authorized_by=subject, authorization_reference=payload["authorization_reference"],
        starts_at=datetime.fromisoformat(payload["starts_at"]),
        expires_at=datetime.fromisoformat(payload["expires_at"]),
        allowed_scan_types=payload["allowed_scan_types"],
        allowed_domains=payload["allowed_domains"], allowed_networks=payload["allowed_networks"],
        repository_roots=payload["repository_roots"], allow_production=payload["allow_production"],
    )


def create_security_router(
    *, verifier: KeycloakOIDCVerifier, control_plane: SecurityControlPlane,
    worker_client_id: str, evidence_store: EvidenceStore | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/security", tags=["security-workspace"])

    def human(request: Request):
        _require_tls(request)
        try:
            return verifier.verify(_bearer(request))
        except IdentityError as error:
            raise HTTPException(status_code=401, detail="Human identity verification failed") from error

    def worker(request: Request) -> WorkerPrincipal:
        _require_tls(request)
        try:
            return verifier.verify_worker(_bearer(request), worker_client_id)
        except IdentityError as error:
            raise HTTPException(status_code=401, detail="Scanner service identity verification failed") from error

    def translate(error: Exception):
        if isinstance(error, AuthorizationDenied):
            raise HTTPException(status_code=403, detail=str(error)) from error
        if isinstance(error, AdmissionDenied):
            raise HTTPException(status_code=409, detail=str(error)) from error
        if isinstance(error, (ValueError, TypeError)):
            raise HTTPException(status_code=400, detail=str(error)) from error
        raise error

    @router.get("/me")
    async def get_current_identity(request: Request):
        actor = human(request)
        return {
            "subject": actor.subject,
            "email": actor.email,
            "display_name": actor.display_name,
            "roles": sorted(actor.roles),
        }

    @router.get("/workspaces")
    async def list_workspaces(request: Request):
        actor = human(request)
        try:
            return {"workspaces": control_plane.list_workspaces(actor)}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.get("/workspaces/{workspace_id}/approvals")
    async def list_approvals(workspace_id: str, request: Request):
        actor = human(request)
        try:
            status = request.query_params.get("status")
            limit = int(request.query_params.get("limit", "100"))
            return {"approvals": control_plane.list_approvals(actor, workspace_id, status, limit)}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.get("/workspaces/{workspace_id}/members")
    async def list_members(workspace_id: str, request: Request):
        actor = human(request)
        try:
            workspaces = control_plane.list_workspaces(actor)
            if not any(item["workspace_id"] == workspace_id for item in workspaces):
                raise AuthorizationDenied("Workspace membership is required")
            return {"members": control_plane.list_members(actor, workspace_id)}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/workspaces")
    async def create_workspace(request: Request):
        actor = human(request)
        try:
            body = await request.json()
            control_plane.create_workspace(actor, body.get("workspace_id"), body.get("name"))
            return {"created": True, "workspace_id": body["workspace_id"]}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/workspaces/{workspace_id}/members")
    async def add_member(workspace_id: str, request: Request):
        actor = human(request)
        try:
            body = await request.json()
            member = verifier.verify(body.get("member_access_token", ""))
            control_plane.add_member(actor, workspace_id, member, body.get("role", ""))
            return {"added": True, "subject": member.subject, "role": body["role"]}
        except IdentityError as error:
            raise HTTPException(status_code=400, detail="Member must present a valid verified OIDC identity") from error
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/workspaces/{workspace_id}/members/{member_subject}/role")
    async def update_member_role(workspace_id: str, member_subject: str, request: Request):
        actor = human(request)
        try:
            body = await request.json()
            control_plane.update_member_role(actor, workspace_id, member_subject, body.get("role", ""))
            return {"updated": True, "subject": member_subject, "role": body["role"]}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/workspaces/{workspace_id}/members/{member_subject}/remove")
    async def remove_member(workspace_id: str, member_subject: str, request: Request):
        actor = human(request)
        try:
            return {"removed": control_plane.remove_member(actor, workspace_id, member_subject)}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/approvals")
    async def request_approval(request: Request):
        actor = human(request)
        try:
            body = await request.json()
            scope = _scope(body.get("scope"), actor.subject)
            approval_id = control_plane.request_approval(actor, scope, body.get("justification", ""))
            return {"approval_id": approval_id, "status": "pending"}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/approvals/{approval_id}/approve")
    async def approve(approval_id: str, request: Request):
        actor = human(request)
        try:
            body = await request.json()
            control_plane.approve(actor, approval_id, body.get("reason", ""))
            return {"approval_id": approval_id, "status": "approved"}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/approvals/{approval_id}/reject")
    async def reject(approval_id: str, request: Request):
        actor = human(request)
        try:
            body = await request.json()
            control_plane.reject(actor, approval_id, body.get("reason", ""))
            return {"approval_id": approval_id, "status": "rejected"}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/engagements")
    async def create_engagement(request: Request):
        actor = human(request)
        try:
            body = await request.json()
            scope = _scope(body.get("scope"), actor.subject)
            record_id = control_plane.create_engagement(actor, scope, body.get("approval_id", ""))
            return {"created": True, "record_id": record_id, "engagement_id": scope.engagement_id}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/workspaces/{workspace_id}/engagements/{engagement_id}/revoke")
    async def revoke_engagement(workspace_id: str, engagement_id: str, request: Request):
        actor = human(request)
        try:
            body = await request.json()
            changed = control_plane.revoke_engagement(actor, workspace_id, engagement_id, body.get("reason", ""))
            return {"revoked": changed}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/scans")
    async def submit_scan(request: Request):
        actor = human(request)
        try:
            body = await request.json()
            job_id = control_plane.submit_scan(
                actor, workspace_id=body.get("workspace_id", ""),
                engagement_id=body.get("engagement_id", ""), approval_id=body.get("approval_id", ""),
                scan_type=body.get("scan_type", ""), scanner=body.get("scanner", ""),
                target=body.get("target", ""),
            )
            return {"job_id": job_id, "status": "queued"}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.get("/workspaces/{workspace_id}/scans")
    async def list_scans(workspace_id: str, request: Request):
        actor = human(request)
        try:
            limit = int(request.query_params.get("limit", "50"))
            return {"jobs": control_plane.list_jobs(actor, workspace_id, limit)}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.get("/workspaces/{workspace_id}/scans/{job_id}")
    async def get_scan(workspace_id: str, job_id: str, request: Request):
        actor = human(request)
        try:
            return control_plane.get_job(actor, workspace_id, job_id)
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.get("/workspaces/{workspace_id}/scans/{job_id}/evidence")
    async def get_scan_evidence(workspace_id: str, job_id: str, request: Request):
        actor = human(request)
        try:
            control_plane.get_job(actor, workspace_id, job_id)
            if evidence_store is None:
                raise HTTPException(status_code=503, detail="Evidence storage is not configured")
            return evidence_store.read(workspace_id, job_id)
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail="Scan evidence was not found") from error

    @router.get("/worker/jobs/queued")
    async def queued_jobs(request: Request):
        service = worker(request)
        try:
            limit = int(request.query_params.get("limit", "20"))
            return {"jobs": control_plane.queued_jobs(service, limit)}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/worker/jobs/{job_id}/claim")
    async def claim_job(job_id: str, request: Request):
        service = worker(request)
        try:
            return control_plane.claim_job(service, job_id)
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    @router.post("/worker/jobs/{job_id}/complete")
    async def complete_job(job_id: str, request: Request):
        service = worker(request)
        try:
            body = await request.json()
            if type(body.get("succeeded")) is not bool:
                raise ValueError("succeeded must be a boolean")
            control_plane.complete_job(service, job_id, succeeded=body["succeeded"],
                                       evidence_digest=body.get("evidence_digest"))
            return {"completed": True}
        except (AuthorizationDenied, AdmissionDenied, ValueError, TypeError) as error:
            translate(error)

    return router
