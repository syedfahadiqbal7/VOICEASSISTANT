"""Synchronous worker orchestration for admitted security scan jobs."""
from __future__ import annotations

from security.control_plane import AdmissionDenied, SecurityControlPlane
from security.oidc_identity import WorkerPrincipal
from security.scanner_worker import DockerScannerWorker
from security.evidence_store import EvidenceStore


class SecurityScanWorkerService:
    def __init__(self, control_plane: SecurityControlPlane,
                 scanner: DockerScannerWorker, evidence: EvidenceStore):
        self.control_plane = control_plane
        self.scanner = scanner
        self.evidence = evidence

    def execute_next(self, worker: WorkerPrincipal, limit: int = 20) -> list[dict]:
        completed = []
        for item in self.control_plane.queued_jobs(worker, limit):
            try:
                completed.append(self.execute(worker, item["job_id"]))
            except AdmissionDenied:
                continue
        return completed

    def execute(self, worker: WorkerPrincipal, job_id: str) -> dict:
        job = self.control_plane.claim_job(worker, job_id)
        try:
            result = self.scanner.run(job["scanner"], job["target"], authorization_check=lambda: self.control_plane.job_still_authorized(worker, job_id))
            digest = self.evidence.save(job["workspace_id"], job_id, result)
            self.control_plane.complete_job(worker, job_id, succeeded=True, evidence_digest=digest)
            return {
                "job_id": job_id, "status": "succeeded", "scanner": result.scanner,
                "finding_count": len(result.findings), "evidence_digest": digest,
            }
        except Exception:
            self.control_plane.complete_job(worker, job_id, succeeded=False)
            raise
