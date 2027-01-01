# mobile_api/server.py
"""
FastAPI + WebSocket server for Mobile App.
Port 8765 pe chalega.
"""

import asyncio
import base64
import hmac
import ipaddress
import logging
import os
import threading
import time
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Response
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
from mobile_api.connection_manager import manager
from mobile_api.bridge import bridge
from mobile_api.device_registry import registry as mobile_devices
from mobile_api.authorization import is_allowed
from mobile_api.rate_limiter import DeviceRateLimiter
from mobile_api.pairing import PairingCoordinator, PairingError
from mobile_api.tls_config import TLSCertificateError, validate_tls_certificate
from mobile_api.remote_sessions import RemoteSessionError, RemoteSessionStore
from mobile_api.signaling import canonical_json
from mobile_api.remote_signaling import create_remote_signaling_router
from mobile_api.ice_config import IceConfigurationError, build_ice_server_config
from agent.remote_identity import RemoteIdentityError, get_remote_identity_store
from mobile_api.human_auth import actor_response, authenticate_human_request
from mobile_api.oidc_browser import create_oidc_browser_router
from mobile_api.workspace_rbac import create_workspace_router

logger = logging.getLogger("voiceassistant.mobile_api")
_server_lock = threading.Lock()
_server_stop_requested = threading.Event()
_active_server = None
_active_server_loop = None
manager.on_disconnect = bridge.client_disconnected
mobile_rate_limiter = DeviceRateLimiter()
pairing_coordinator = PairingCoordinator(mobile_devices)
remote_session_store = RemoteSessionStore()
remote_identity_store = get_remote_identity_store()

app = FastAPI(title="VoiceAssistant Mobile API", version="1.1")

remote_signaling_router = create_remote_signaling_router(
    session_store=remote_session_store,
    device_registry=mobile_devices,
    identity_store=remote_identity_store,
    rate_limiter=mobile_rate_limiter,
)
app.include_router(remote_signaling_router)
app.include_router(create_oidc_browser_router())
app.include_router(create_workspace_router())

_desktop_webrtc_lock = threading.RLock()
_desktop_webrtc_futures = {}


def start_desktop_webrtc_peer(session_id: str, device_id: str) -> bool:
    """Start the local WebRTC peer on the mobile API's own event loop."""
    with _server_lock:
        loop = _active_server_loop
    if loop is None or loop.is_closed() or not loop.is_running():
        return False
    if not remote_session_store.authorize_desktop(
        session_id=session_id, device_id=device_id, registry=mobile_devices,
    ):
        return False
    with _desktop_webrtc_lock:
        current = _desktop_webrtc_futures.get(session_id)
        if current is not None and not current.done():
            return True
        from mobile_api.desktop_webrtc import run_desktop_webrtc_peer
        future = asyncio.run_coroutine_threadsafe(
            run_desktop_webrtc_peer(
                session_id=session_id,
                device_id=device_id,
                attach_local_peer=remote_signaling_router.attach_local_desktop_peer,
                session_store=remote_session_store,
                device_registry=mobile_devices,
                identity_store=remote_identity_store,
            ),
            loop,
        )
        _desktop_webrtc_futures[session_id] = future

        def _completed(done_future):
            with _desktop_webrtc_lock:
                if _desktop_webrtc_futures.get(session_id) is done_future:
                    _desktop_webrtc_futures.pop(session_id, None)
            try:
                done_future.result()
            except concurrent.futures.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "Desktop WebRTC peer terminated",
                    extra={"event": "mobile.desktop_webrtc_terminated"},
                )

        import concurrent.futures
        future.add_done_callback(_completed)
    return True


def stop_desktop_webrtc_peer(session_id: str) -> bool:
    """Stop and release the local peer when its owner revokes the session."""
    with _desktop_webrtc_lock:
        future = _desktop_webrtc_futures.pop(session_id, None)
    if future is None:
        return False
    return future.cancel()


# The optional on-prem Security workspace is enabled only when its OIDC
# configuration is explicitly supplied. Device-level mobile roles are never
# accepted as human approval identities.
if os.getenv("VOICEASSISTANT_SECURITY_ENABLED", "").strip().lower() == "true":
    from security.api import create_security_router
    from security.control_plane import SecurityControlPlane
    from security.engagement_store import SecurityEngagementStore
    from security.oidc_identity import KeycloakOIDCVerifier, OIDCSettings

    _security_issuer = os.environ["VOICEASSISTANT_OIDC_ISSUER"]
    _security_audience = os.environ["VOICEASSISTANT_OIDC_AUDIENCE"]
    _security_client_id = os.environ["VOICEASSISTANT_OIDC_CLIENT_ID"]
    _security_worker_client_id = os.environ["VOICEASSISTANT_OIDC_WORKER_CLIENT_ID"]
    _security_data_dir = Path(os.getenv(
        "VOICEASSISTANT_SECURITY_DATA_DIR", str(Path.home() / ".voiceassistant" / "security")
    )).expanduser()
    _security_allowed_azp = tuple(
        value.strip() for value in os.getenv(
            "VOICEASSISTANT_OIDC_ALLOWED_AZP", "voiceassistant-mobile"
        ).split(",") if value.strip()
    )
    if not _security_allowed_azp:
        raise RuntimeError("VOICEASSISTANT_OIDC_ALLOWED_AZP must contain at least one public client ID")
    _security_verifier = KeycloakOIDCVerifier(OIDCSettings(
        issuer=_security_issuer, audience=_security_audience, client_id=_security_client_id,
        allowed_authorized_parties=_security_allowed_azp,
    ))
    from security.evidence_store import EvidenceStore

    _security_engagements = SecurityEngagementStore(os.getenv(
        "VOICEASSISTANT_SECURITY_ENGAGEMENT_STORE", str(_security_data_dir / "engagements.json")
    ))
    _security_control_plane = SecurityControlPlane(os.getenv(
        "VOICEASSISTANT_SECURITY_CONTROL_STORE", str(_security_data_dir / "control-plane.json")
    ), _security_engagements)
    _security_evidence_store = EvidenceStore(os.getenv(
        "VOICEASSISTANT_SECURITY_EVIDENCE_DIR", str(_security_data_dir / "evidence")
    ))
    app.include_router(create_security_router(
        verifier=_security_verifier, control_plane=_security_control_plane,
        worker_client_id=_security_worker_client_id, evidence_store=_security_evidence_store,
    ))

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
async def root():
    return {
        "status": "online",
        "service": "VoiceAssistant Mobile API",
        "connections": manager.connection_count()
    }


@app.get("/health")
async def health():
    return {"ok": True, "clients": manager.connection_count()}

@app.get("/identity/me")
async def get_human_identity(request: Request):
    """Return the cryptographically verified human identity for a Bearer token.

    This endpoint deliberately returns no workspace, role, or permission claims.
    Those are application authorization data and must be resolved independently.
    """
    actor = authenticate_human_request(request)
    return {"authenticated": True, "actor": actor_response(actor)}


def _is_loopback_request(request: Request) -> bool:
    """Pairing administration endpoints are callable only by the desktop itself."""
    import ipaddress

    client = request.client
    if client is None:
        return False
    try:
        return ipaddress.ip_address(client.host).is_loopback
    except ValueError:
        return False


def _require_loopback(request: Request) -> None:
    # Reject browser-originated calls as well as remote clients. The API currently
    # has permissive CORS for the companion app; pairing administration must not
    # become a localhost CSRF primitive for arbitrary websites.
    if not _is_loopback_request(request) or request.headers.get("origin"):
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="Pairing administration is available only to the local desktop process")


def _require_https_pairing_request(request: Request) -> None:
    # The phone sends the one-time challenge and receives its device secret here.
    # Refuse plaintext HTTP even if someone bypasses the QR scanner client.
    if request.url.scheme.lower() != "https":
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="QR pairing requires HTTPS")


@app.post("/pairing/sessions")
async def create_pairing_session(request: Request):
    _require_loopback(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise PairingError("Invalid pairing request")
        return {"ok": True, "qr_payload": pairing_coordinator.create_session(
            data.get("endpoint_url", ""), data.get("ttl_seconds", 120)
        )}
    except PairingError as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(error)) from error


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _create_remote_session_qr(data: dict) -> dict:
    """Create a signed, short-lived QR grant for an already paired device."""
    allowed = {"device_id", "endpoint_url", "challenge_ttl_seconds", "session_ttl_seconds"}
    if set(data) - allowed:
        raise RemoteSessionError("Remote-session request contains unsupported fields")
    endpoint = pairing_coordinator._validate_endpoint(data.get("endpoint_url", ""))
    device_id = data.get("device_id", "")
    now_ms = int(time.time() * 1000)
    identity = remote_identity_store.status()
    if not identity.get("initialized"):
        raise RemoteSessionError(
            "Desktop remote identity is not initialized; run remote_identity_cli.py bootstrap first"
        )
    challenge = remote_session_store.create_challenge(
        device_id,
        mobile_devices,
        challenge_ttl_seconds=data.get("challenge_ttl_seconds", 90),
        session_ttl_seconds=data.get("session_ttl_seconds", 600),
        now_ms=now_ms,
    )
    grant = {
        "protocol_version": 1,
        "endpoint": endpoint,
        "session_id": challenge["session_id"],
        "device_id": device_id,
        "challenge": challenge["challenge"],
        "issued_at_ms": now_ms,
        "expires_at_ms": challenge["expires_at_ms"],
        "desktop_identity_id": identity["identity_id"],
    }
    try:
        signature = remote_identity_store.sign(canonical_json(grant))
    except Exception:
        remote_session_store.revoke_session(challenge["session_id"])
        raise
    return {
        "type": "voiceassistant_remote_session",
        "version": 1,
        "endpoint": endpoint,
        "session_id": challenge["session_id"],
        "device_id": device_id,
        "challenge": challenge["challenge"],
        "issued_at_ms": now_ms,
        "expires_at_ms": challenge["expires_at_ms"],
        "desktop_identity": {
            "identity_id": identity["identity_id"],
            "algorithm": identity["algorithm"],
            "public_key": identity["public_key"],
            "fingerprint_sha256": identity["fingerprint_sha256"],
        },
        "grant_signature": _b64url_encode(signature),
    }


def _redeem_remote_session_challenge(data: dict) -> dict:
    required = {
        "session_id", "device_id", "challenge", "issued_at_ms", "signature",
    }
    if set(data) != required:
        raise RemoteSessionError("Remote-session proof fields are incomplete or unsupported")
    return remote_session_store.complete_challenge(
        session_id=data["session_id"],
        device_id=data["device_id"],
        challenge=data["challenge"],
        issued_at_ms=data["issued_at_ms"],
        signature=data["signature"],
        registry=mobile_devices,
    )


@app.post("/remote/sessions")
async def create_remote_session(request: Request):
    _require_loopback(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise RemoteSessionError("Invalid remote-session request")
        return {"ok": True, "qr_payload": _create_remote_session_qr(data)}
    except (RemoteSessionError, PairingError, RemoteIdentityError, ValueError) as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/remote/sessions/redeem")
async def redeem_remote_session(request: Request):
    _require_https_pairing_request(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise RemoteSessionError("Invalid remote-session proof")
        ticket = _redeem_remote_session_challenge(data)
        return {"ok": True, **ticket}
    except RemoteSessionError as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail=str(error)) from error


@app.post("/remote/sessions/revoke")
async def revoke_remote_session(request: Request):
    _require_loopback(request)
    data = await request.json()
    if not isinstance(data, dict):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid remote-session revocation")
    if "session_id" in data and len(data) == 1:
        return {"revoked": remote_session_store.revoke_session(data["session_id"])}
    if "device_id" in data and len(data) == 1:
        return {"revoked_sessions": remote_session_store.revoke_device(data["device_id"])}
    from fastapi import HTTPException
    raise HTTPException(status_code=400, detail="Specify exactly one session_id or device_id")


@app.get("/remote/sessions/status")
async def remote_session_status(request: Request):
    _require_loopback(request)
    return remote_session_store.snapshot()


@app.get("/remote/ice-servers")
async def remote_ice_servers(request: Request, response: Response):
    """Return STUN endpoints and short-lived TURN credentials to an active paired device."""
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    _require_https_pairing_request(request)
    session_id = request.headers.get("x-voiceassistant-session-id", "")
    access_ticket = request.headers.get("x-voiceassistant-session-ticket", "")
    device_id = request.headers.get("x-voiceassistant-device-id", "")
    if not session_id or not access_ticket or not device_id:
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="A device-bound remote session is required")
    if not remote_session_store.authenticate(
        session_id=session_id,
        device_id=device_id,
        access_ticket=access_ticket,
        registry=mobile_devices,
    ):
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Remote session is expired, revoked or unauthorized")
    principal = mobile_devices.get_device_principal(device_id)
    if not principal:
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Paired device is no longer authorized")
    decision = mobile_rate_limiter.consume(device_id, "remote_ice_config")
    if not decision.allowed:
        from fastapi import HTTPException
        raise HTTPException(status_code=429, detail="ICE configuration request rate limit exceeded")
    try:
        return build_ice_server_config(device_id)
    except IceConfigurationError as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail="ICE service is not configured") from error


@app.get("/pairing/pending")
async def list_pairing_requests(request: Request):
    _require_loopback(request)
    return {"requests": pairing_coordinator.pending_requests()}


@app.post("/pairing/approve")
async def approve_pairing_request(request: Request):
    _require_loopback(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise PairingError("Invalid pairing approval")
        accepted = pairing_coordinator.approve(data.get("request_id", ""), data.get("role", "operator"))
        return {"ok": accepted}
    except PairingError as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/pairing/deny")
async def deny_pairing_request(request: Request):
    _require_loopback(request)
    data = await request.json()
    if not isinstance(data, dict):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid pairing denial")
    return {"ok": pairing_coordinator.deny(data.get("request_id", ""))}


@app.post("/pairing/cancel")
async def cancel_pairing_session(request: Request):
    _require_loopback(request)
    data = await request.json()
    if not isinstance(data, dict):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid pairing cancellation")
    return {"ok": pairing_coordinator.cancel(data.get("session_id", ""))}


@app.post("/pairing/request")
async def submit_pairing_request(request: Request):
    _require_https_pairing_request(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise PairingError("Invalid pairing request")
        result = pairing_coordinator.submit_request(
            data.get("session_id", ""),
            data.get("secret", ""),
            data.get("device_name", ""),
            data.get("public_key_ed25519", ""),
            data.get("proof_signature", ""),
        )
        return {"ok": True, **result}
    except PairingError as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/pairing/result")
async def get_pairing_result(request: Request):
    _require_https_pairing_request(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise PairingError("Invalid pairing result request")
        return pairing_coordinator.poll_result(data.get("session_id", ""), data.get("secret", ""))
    except PairingError as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(error)) from error

@app.post("/pairing/complete")
async def complete_pairing_result(request: Request):
    _require_https_pairing_request(request)
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise PairingError("Invalid pairing completion request")
        pairing_coordinator.complete_result(data.get("session_id", ""), data.get("secret", ""))
        return {"status": "completed"}
    except PairingError as error:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(error)) from error


def _max_mobile_connections() -> int:
    raw = os.environ.get("VOICEASSISTANT_MOBILE_MAX_CONNECTIONS", "5").strip()
    try:
        value = int(raw)
    except ValueError as error:
        raise RuntimeError("VOICEASSISTANT_MOBILE_MAX_CONNECTIONS must be an integer from 1 to 32") from error
    if not 1 <= value <= 32:
        raise RuntimeError("VOICEASSISTANT_MOBILE_MAX_CONNECTIONS must be between 1 and 32")
    return value


def _expected_mobile_token() -> str:
    return os.environ.get("VOICEASSISTANT_MOBILE_TOKEN", "").strip()


def _mobile_principal(headers):
    """Authenticate direct credentials or a short-lived device-bound remote ticket."""
    remote_session_id = headers.get("x-voiceassistant-session-id", "")
    remote_ticket = headers.get("x-voiceassistant-session-ticket", "")
    if remote_session_id or remote_ticket:
        device_id = headers.get("x-voiceassistant-device-id", "")
        if not remote_session_id or not remote_ticket or not device_id:
            return None
        if not remote_session_store.authenticate(
            session_id=remote_session_id,
            device_id=device_id,
            access_ticket=remote_ticket,
            registry=mobile_devices,
        ):
            return None
        return mobile_devices.get_device_principal(device_id)

    if mobile_devices.is_configured():
        return mobile_devices.authenticate_principal(
            headers.get("x-voiceassistant-device-id", ""),
            headers.get("x-voiceassistant-device-token", ""),
        )

    expected = _expected_mobile_token()
    supplied = headers.get("x-voiceassistant-token", "")
    if expected:
        if hmac.compare_digest(supplied, expected):
            return {"device_id": "legacy-shared-token", "name": "Legacy shared-token client", "role": "operator"}
        return None

    # No credentials are accepted only for an explicitly loopback-only listener.
    if os.environ.get("VOICEASSISTANT_MOBILE_HOST", "127.0.0.1") in ("127.0.0.1", "localhost", "::1"):
        return {"device_id": "loopback-local", "name": "Loopback local client", "role": "operator"}
    return None


def _authenticate_mobile_headers(headers) -> bool:
    """Compatibility helper retained for existing authentication tests."""
    return _mobile_principal(headers) is not None


def _reauthenticate_mobile_principal(websocket):
    """Re-resolve role and credentials so revocation/role changes take effect."""
    try:
        return _mobile_principal(websocket.headers)
    except Exception:
        logger.exception("Mobile device revalidation failed", extra={"event": "mobile.device_revalidation_failed"})
        return None


def _reauthenticate_mobile(websocket) -> bool:
    return _reauthenticate_mobile_principal(websocket) is not None


def _validate_user_message(data: dict) -> str:
    text = data.get("text", "")
    if not isinstance(text, str):
        raise ValueError("Message text must be a string")
    text = text.strip()
    if len(text) > 10000:
        raise ValueError("Message exceeds the 10,000 character limit")
    return text


def _validate_approval_response(data: dict) -> tuple[str, bool]:
    request_id = data.get("request_id")
    approved = data.get("approved", False)
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        raise ValueError("Invalid approval request_id")
    if not isinstance(approved, bool):
        raise ValueError("Approval value must be a JSON boolean")
    return request_id, approved


async def _resolve_mobile_approval(websocket, request_id: str, approved: bool, conn_id: str) -> bool:
    accepted = bridge.resolve_approval(request_id, approved, client_id=conn_id)
    await manager.send_personal(websocket, {
        "type": "approval_ack",
        "request_id": request_id,
        "accepted": accepted,
    })
    return accepted


def _validate_job_id(data: dict) -> str:
    job_id = data.get("job_id", data.get("id"))
    if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 128:
        raise ValueError("Invalid schedule job_id")
    return job_id.strip()


def _trusted_proxy_ips_from_env() -> str:
    raw = os.environ.get("VOICEASSISTANT_TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if not values or "*" in values:
        raise RuntimeError("VOICEASSISTANT_TRUSTED_PROXY_IPS must contain explicit proxy IPs/CIDRs; wildcard is forbidden")
    for value in values:
        try:
            network = ipaddress.ip_network(value, strict=False)
        except ValueError as error:
            raise RuntimeError(f"Invalid VOICEASSISTANT_TRUSTED_PROXY_IPS entry: {value}") from error
        if network.prefixlen == 0:
            raise RuntimeError("VOICEASSISTANT_TRUSTED_PROXY_IPS cannot contain a world-wide network")
    return ",".join(values)


def _tls_options_from_env() -> dict:
    certfile = os.environ.get("VOICEASSISTANT_TLS_CERTFILE", "").strip()
    keyfile = os.environ.get("VOICEASSISTANT_TLS_KEYFILE", "").strip()
    public_url = os.environ.get("VOICEASSISTANT_MOBILE_PUBLIC_URL", "").strip()
    if bool(certfile) != bool(keyfile):
        raise RuntimeError("Configure both VOICEASSISTANT_TLS_CERTFILE and VOICEASSISTANT_TLS_KEYFILE")
    if not certfile:
        if public_url:
            logger.info("Mobile public HTTPS URL is configured; TLS must terminate at the trusted reverse proxy", extra={"event": "mobile.tls_upstream_termination"})
        return {}
    try:
        metadata = validate_tls_certificate(certfile, keyfile, public_url=public_url or None)
    except TLSCertificateError as error:
        raise RuntimeError(f"Mobile TLS preflight failed: {error}") from error
    if metadata["renewal_warning"]:
        logger.warning("Mobile API TLS certificate expires in %.1f days", metadata["days_remaining"], extra={"event": "mobile.tls_certificate_renewal_due"})
    else:
        logger.info("Mobile API TLS certificate validated; %.1f days remain", metadata["days_remaining"], extra={"event": "mobile.tls_certificate_validated"})
    return {"ssl_certfile": certfile, "ssl_keyfile": keyfile}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    try:
        principal = _mobile_principal(websocket.headers)
    except Exception:
        # A corrupt/unreadable encrypted registry is a hard authentication failure.
        logger.exception("Mobile device registry could not be read", extra={"event": "mobile.device_registry_failed"})
        await websocket.close(code=1011, reason="Mobile authentication is unavailable")
        return
    if principal is None:
        await websocket.close(code=1008, reason="Mobile authentication required")
        return

    try:
        max_connections = _max_mobile_connections()
    except RuntimeError:
        logger.exception("Invalid mobile connection limit configuration", extra={"event": "mobile.connection_limit_invalid"})
        await websocket.close(code=1011, reason="Invalid server connection limit configuration")
        return

    conn_id = await manager.connect(websocket, max_connections=max_connections)
    if conn_id is None:
        await websocket.close(code=1013, reason="Mobile connection capacity reached")
        return
    manager.set_role(websocket, principal["role"])

    await manager.send_personal(websocket, {
        "type": "connected",
        "message": "Connected to VoiceAssistant",
        "conn_id": conn_id
    })

    # Push current session_state on connect
    try:
        state = bridge.get_session_state()
        if state:
            await manager.send_personal(websocket, {
                "type": "session_state",
                "state": state
            })
    except Exception as e:
        logger.exception("Initial mobile session-state delivery failed", extra={"event": "mobile.session_state_failed"})

    try:
        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_json(), timeout=10)
            except asyncio.TimeoutError:
                refreshed = _reauthenticate_mobile_principal(websocket)
                if refreshed is None:
                    await websocket.close(code=1008, reason="Mobile device is no longer authorized")
                    manager.disconnect(websocket)
                    break
                principal = refreshed
                manager.set_role(websocket, principal["role"])
                continue
            refreshed = _reauthenticate_mobile_principal(websocket)
            if refreshed is None:
                await websocket.close(code=1008, reason="Mobile device is no longer authorized")
                manager.disconnect(websocket)
                break
            principal = refreshed
            manager.set_role(websocket, principal["role"])
            if not isinstance(data, dict):
                await manager.send_personal(websocket, {"type": "error", "message": "Message must be a JSON object"})
                continue
            msg_type = data.get("type")
            if not is_allowed(principal["role"], msg_type):
                logger.warning(
                    "Denied mobile command %r for role %s",
                    msg_type,
                    principal["role"],
                    extra={"event": "mobile.authorization_denied"},
                )
                await manager.send_personal(websocket, {
                    "type": "error",
                    "message": "This device is not authorized to perform that operation.",
                })
                continue
            rate_decision = mobile_rate_limiter.consume(principal["device_id"], str(msg_type or ""))
            if not rate_decision.allowed:
                await manager.send_personal(websocket, {
                    "type": "error",
                    "message": "Rate limit exceeded; slow down and retry."
                })
                if rate_decision.close_connection:
                    await websocket.close(code=1013, reason="Device message rate limit exceeded")
                    manager.disconnect(websocket)
                    break
                continue

            if msg_type == "user_message":
                try:
                    text = _validate_user_message(data)
                except ValueError as e:
                    await manager.send_personal(websocket, {"type": "error", "message": str(e)})
                    continue
                if text:
                    logger.info("Received mobile message (%s characters)", len(text), extra={"event": "mobile.message_received"})
                    bridge.process_mobile_message(text)

            elif msg_type == "approval_response":
                try:
                    request_id, approved = _validate_approval_response(data)
                except ValueError as e:
                    await manager.send_personal(websocket, {"type": "error", "message": str(e)})
                    continue
                await _resolve_mobile_approval(websocket, request_id, approved, conn_id)

            elif msg_type == "get_session_state":
                state = bridge.get_session_state()
                await manager.send_personal(websocket, {
                    "type": "session_state",
                    "state": state
                })

            elif msg_type == "list_schedules":
                jobs = bridge.list_schedules()
                await manager.send_personal(websocket, {
                    "type": "schedules",
                    "jobs": jobs
                })

            elif msg_type == "list_schedule_history":
                records = bridge.list_schedule_history(limit=50)
                await manager.send_personal(websocket, {
                    "type": "schedule_history",
                    "records": records,
                })

            elif msg_type == "cancel_schedule":
                try:
                    job_id = _validate_job_id(data)
                except ValueError as error:
                    await manager.send_personal(websocket, {"type": "error", "message": str(error)})
                    continue
                ok = bridge.cancel_schedule(job_id)
                await manager.send_personal(websocket, {
                    "type": "schedule_cancelled",
                    "job_id": job_id,
                    "ok": ok
                })
                # refresh list
                jobs = bridge.list_schedules()
                await manager.send_personal(websocket, {
                    "type": "schedules",
                    "jobs": jobs
                })

            elif msg_type == "undo_last":
                try:
                    result = bridge.undo_last()
                except Exception as error:
                    logger.exception("Mobile undo request failed", extra={"event": "mobile.undo_failed"})
                    result = {"ok": False, "message": "Undo could not be completed"}
                await manager.send_personal(websocket, {"type": "undo_result", "result": result})
                await manager.send_personal(websocket, {
                    "type": "session_state",
                    "state": bridge.get_session_state(),
                })

            elif msg_type == "ping":
                await manager.send_personal(websocket, {"type": "pong"})

            else:
                await manager.send_personal(websocket, {
                    "type": "error",
                    "message": f"Unknown type: {msg_type}"
                })

    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as e:
        logger.exception("Mobile WebSocket terminated unexpectedly", extra={"event": "mobile.websocket_failed"})
        manager.disconnect(websocket)


def stop_server() -> bool:
    """Request graceful shutdown, including when startup is still racing."""
    _server_stop_requested.set()
    with _server_lock:
        server = _active_server
        loop = _active_server_loop
    if server is None or loop is None or loop.is_closed():
        return False
    try:
        loop.call_soon_threadsafe(setattr, server, "should_exit", True)
        return True
    except RuntimeError:
        return False


def _non_loopback_bind_refused(host: str, token: str, tls_configured: bool) -> bool:
    """Whether a LAN bind must be refused for lack of any authentication path.

    Loopback binds are always allowed. A non-loopback bind is refused only when
    there is no enrolled device, no >=32-char shared token, AND no TLS. When TLS
    is served (the desktop's auto self-signed certificate for QR pairing, or an
    operator certificate) the bind is permitted because the /ws endpoint still
    rejects every unauthenticated non-loopback client (see _mobile_principal).
    """
    if host in ("127.0.0.1", "localhost", "::1"):
        return False
    return not mobile_devices.is_configured() and len(token) < 32 and not tls_configured


def reset_for_restart() -> None:
    """Clear the one-shot shutdown latch so the server may be started again.

    Only call this after the previous server thread has fully stopped (joined).
    Used to rebind the mobile API from loopback to the LAN with TLS when the user
    starts QR pairing, without tearing down the whole desktop process.
    """
    with _server_lock:
        global _active_server, _active_server_loop
        _active_server = None
        _active_server_loop = None
    _server_stop_requested.clear()


def start_server(host: str = "127.0.0.1", port: int = 8765):
    if _server_stop_requested.is_set():
        logger.info("Mobile API startup skipped because shutdown was already requested", extra={"event": "mobile.startup_cancelled"})
        return
    token = _expected_mobile_token()
    _max_mobile_connections()  # Fail fast on invalid connection-cap configuration.
    # Validate TLS up front. When the desktop serves TLS — its own auto-generated
    # self-signed certificate for one-step QR pairing, or an operator-provided
    # certificate — a non-loopback bind is safe without a shared token, because
    # the /ws endpoint still rejects every unauthenticated non-loopback client
    # (see _mobile_principal: the free principal is granted only for a loopback
    # VOICEASSISTANT_MOBILE_HOST). Pairing issues per-device credentials.
    tls_options = _tls_options_from_env()
    if _non_loopback_bind_refused(host, token, bool(tls_options)):
        raise RuntimeError(
            "Remote mobile access refused: serve TLS (the desktop does this "
            "automatically during QR pairing), enroll a device with "
            "mobile_device_cli.py, or configure VOICEASSISTANT_MOBILE_TOKEN "
            "with a random secret of at least 32 characters."
        )
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    bridge.set_event_loop(loop)

    trusted_proxy_ips = _trusted_proxy_ips_from_env()
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        loop="asyncio",
        ws_max_size=1_048_576,
        ws_ping_interval=20,
        ws_ping_timeout=20,
        timeout_graceful_shutdown=2,
        proxy_headers=True,
        forwarded_allow_ips=trusted_proxy_ips,
        **tls_options,
    )
    server = uvicorn.Server(config)

    global _active_server, _active_server_loop
    with _server_lock:
        _active_server = server
        _active_server_loop = loop
        if _server_stop_requested.is_set():
            server.should_exit = True

    scheme = "wss" if tls_options else "ws"
    http_scheme = "https" if tls_options else "http"
    logger.info("Starting mobile API on %s://%s:%s", http_scheme, host, port, extra={"event": "mobile.server_starting"})
    logger.info("Mobile WebSocket endpoint: %s://%s:%s/ws", scheme, host, port, extra={"event": "mobile.websocket_endpoint"})
    if host not in ("127.0.0.1", "localhost", "::1"):
        logger.info("Remote access enabled with per-device or legacy token authentication", extra={"event": "mobile.remote_access_enabled"})
    try:
        loop.run_until_complete(server.serve())
    finally:
        with _server_lock:
            if _active_server is server:
                _active_server = None
                _active_server_loop = None
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()


if __name__ == "__main__":
    start_server()
