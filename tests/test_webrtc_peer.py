from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import queue
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mobile_api.remote_sessions import RemoteSessionStore
from mobile_api.webrtc_command_bridge import WebRtcCommandBridgeError
from mobile_api.signaling import canonical_json
from mobile_api.webrtc_peer import (
    DesktopWebRtcSession,
    WebRtcPeerError,
    _send_bounded_data_channel_response,
    _validate_ice_servers,
)


def test_ice_server_validation_requires_ephemeral_device_bound_turn_credentials():
    device_id = "a" * 32
    username = f"{int(time.time()) + 3600}:{device_id}"
    assert _validate_ice_servers([
        {"urls": ["stun:stun.example.net:3478"]},
        {
            "urls": ["turn:turn.example.net:3478"],
            "username": username,
            "credential": "short-lived",
        },
    ], device_id)[1]["username"] == username

    with pytest.raises(WebRtcPeerError, match="TURN"):
        _validate_ice_servers([{"urls": "turn:turn.example.net:3478"}], device_id)
    with pytest.raises(WebRtcPeerError, match="ephemeral"):
        _validate_ice_servers([{
            "urls": "turn:turn.example.net:3478",
            "username": "static-user",
            "credential": "static-password",
        }], device_id)
    with pytest.raises(WebRtcPeerError, match="scheme"):
        _validate_ice_servers([{"urls": "https://stun.example.net"}], device_id)


def test_desktop_peer_rejects_misbound_signaling_before_enqueue():
    desktop = DesktopWebRtcSession(
        outbound_signaling=queue.Queue(maxsize=2),
        desktop_id="d" * 32,
        mobile_device_id="a" * 32,
        session_id="e" * 32,
        ice_servers=[],
    )
    with pytest.raises(WebRtcPeerError, match="misbound"):
        desktop.handle_signaling({
            "sender_id": "f" * 32,
            "recipient_id": "d" * 32,
            "session_id": "e" * 32,
            "message_type": "sdp.answer",
            "payload": {"type": "answer", "sdp": "v=0"},
        })



class _RemoteAuthRegistry:
    def __init__(self, public_key: bytes):
        self.public_key = public_key
        self.fingerprint = hashlib.sha256(public_key).hexdigest()

    def get_device_identity(self, device_id):
        return {
            "algorithm": "Ed25519",
            "public_key": base64.urlsafe_b64encode(self.public_key).decode().rstrip("="),
            "fingerprint_sha256": self.fingerprint,
        }


class _CaptureDataChannel:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(json.loads(message))


def test_webrtc_remote_auth_proof_issues_local_only_ticket_and_revokes_on_close():
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    registry = _RemoteAuthRegistry(public_key)
    store = RemoteSessionStore()
    device_id = "a" * 32
    challenge = store.create_challenge(device_id, registry)
    statuses = []
    desktop = DesktopWebRtcSession(
        outbound_signaling=queue.Queue(maxsize=2),
        desktop_id="d" * 32,
        mobile_device_id=device_id,
        session_id="e" * 32,
        remote_session_store=store,
        device_registry=registry,
        on_status=statuses.append,
    )
    desktop._remote_auth_challenge = challenge
    channel = _CaptureDataChannel()
    issued_at = int(time.time() * 1000)
    proof = {
        "protocol_version": 1,
        "session_id": challenge["session_id"],
        "device_id": device_id,
        "challenge": challenge["challenge"],
        "issued_at_ms": issued_at,
    }
    signature = private_key.sign(canonical_json(proof))
    desktop._complete_remote_authentication({
        "type": "remote.auth.proof",
        **proof,
        "signature": base64.urlsafe_b64encode(signature).decode().rstrip("="),
    }, channel)

    assert statuses[-1] == "remote_auth_ready"
    assert len(channel.messages) == 1
    assert channel.messages[0]["type"] == "remote.auth.ready"
    assert "access_ticket" not in channel.messages[0]
    assert desktop._remote_auth_ticket
    assert store.authenticate(
        session_id=challenge["session_id"],
        device_id=device_id,
        access_ticket=desktop._remote_auth_ticket,
        registry=registry,
    )
    desktop.close()
    assert store.state(challenge["session_id"]) == "unknown"


def test_webrtc_remote_auth_rejects_invalid_signature_without_issuing_ticket():
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    registry = _RemoteAuthRegistry(public_key)
    store = RemoteSessionStore()
    device_id = "a" * 32
    challenge = store.create_challenge(device_id, registry)
    statuses = []
    desktop = DesktopWebRtcSession(
        outbound_signaling=queue.Queue(maxsize=2),
        desktop_id="d" * 32,
        mobile_device_id=device_id,
        session_id="e" * 32,
        remote_session_store=store,
        device_registry=registry,
        on_status=statuses.append,
    )
    desktop._remote_auth_challenge = challenge
    channel = _CaptureDataChannel()
    issued_at = int(time.time() * 1000)
    proof = {
        "protocol_version": 1,
        "session_id": challenge["session_id"],
        "device_id": device_id,
        "challenge": challenge["challenge"],
        "issued_at_ms": issued_at,
    }
    wrong_signature = Ed25519PrivateKey.generate().sign(canonical_json(proof))
    desktop._complete_remote_authentication({
        "type": "remote.auth.proof",
        **proof,
        "signature": base64.urlsafe_b64encode(wrong_signature).decode().rstrip("="),
    }, channel)

    assert statuses[-1] == "remote_auth_rejected"
    assert channel.messages == []
    assert desktop._remote_auth_ticket is None
    assert store.state(challenge["session_id"]) == "unknown"
    desktop.close()
    assert store.state(challenge["session_id"]) == "unknown"


def test_desktop_peer_negotiates_sdp_and_diagnostic_data_channel(monkeypatch):
    async def scenario():
        import aioice.ice
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        # Keep the in-process smoke test deterministic on hosted Windows runners.
        monkeypatch.setattr(
            aioice.ice,
            "get_host_addresses",
            lambda *args, **kwargs: ["127.0.0.1"],
        )

        outbound = queue.Queue(maxsize=8)
        statuses = []
        private_key = Ed25519PrivateKey.generate()
        public_key = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        registry = _RemoteAuthRegistry(public_key)
        remote_store = RemoteSessionStore()
        desktop = DesktopWebRtcSession(
            outbound_signaling=outbound,
            desktop_id="d" * 32,
            mobile_device_id="a" * 32,
            session_id="e" * 32,
            ice_servers=[],
            remote_session_store=remote_store,
            device_registry=registry,
            on_status=statuses.append,
        )
        mobile = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        channel_open = asyncio.Event()
        auth_ready = asyncio.Event()
        pong_received = asyncio.Event()
        mobile_channel = None
        mobile_states = []
        mobile.on("iceconnectionstatechange", lambda: mobile_states.append(
            "ice:" + mobile.iceConnectionState
        ))
        mobile.on("connectionstatechange", lambda: mobile_states.append(
            "connection:" + mobile.connectionState
        ))

        @mobile.on("datachannel")
        def on_datachannel(channel):
            nonlocal mobile_channel
            mobile_channel = channel

            if channel.readyState == "open":
                channel_open.set()
            else:
                @channel.on("open")
                def on_open():
                    channel_open.set()

            @channel.on("message")
            def on_message(message):
                try:
                    payload = json.loads(message)
                except (TypeError, ValueError):
                    return
                if payload.get("type") == "transport.pong":
                    pong_received.set()
                elif payload.get("type") == "remote.auth.challenge":
                    proof = {
                        "protocol_version": 1,
                        "session_id": payload["session_id"],
                        "device_id": payload["device_id"],
                        "challenge": payload["challenge"],
                        "issued_at_ms": int(time.time() * 1000),
                    }
                    signature = private_key.sign(canonical_json(proof))
                    channel.send(json.dumps({
                        "type": "remote.auth.proof",
                        **proof,
                        "signature": base64.urlsafe_b64encode(signature).decode().rstrip("="),
                    }))
                elif payload.get("type") == "remote.auth.ready":
                    auth_ready.set()

        try:
            desktop.start(timeout=15)
            message_type, offer = outbound.get(timeout=5)
            assert message_type == "sdp.offer"
            assert set(offer) == {"type", "sdp"}
            assert offer["type"] == "offer"
            assert "a=candidate:" in offer["sdp"]
            await asyncio.wait_for(
                mobile.setRemoteDescription(
                    RTCSessionDescription(sdp=offer["sdp"], type="offer")
                ),
                timeout=10,
            )
            answer = await asyncio.wait_for(mobile.createAnswer(), timeout=10)
            await asyncio.wait_for(mobile.setLocalDescription(answer), timeout=20)
            assert mobile.localDescription is not None
            assert "a=candidate:" in mobile.localDescription.sdp
            desktop.handle_signaling({
                "sender_id": "a" * 32,
                "recipient_id": "d" * 32,
                "session_id": "e" * 32,
                "message_type": "sdp.answer",
                "payload": {
                    "type": mobile.localDescription.type,
                    "sdp": mobile.localDescription.sdp,
                },
            })
            try:
                await asyncio.wait_for(channel_open.wait(), timeout=20)
            except asyncio.TimeoutError as error:
                raise AssertionError(
                    "DataChannel did not open; desktop_statuses="
                    + repr(statuses)
                    + "; mobile_states="
                    + repr(mobile_states)
                    + "; mobile_ice="
                    + str(mobile.iceConnectionState)
                    + "; mobile_connection="
                    + str(mobile.connectionState)
                ) from error
            assert mobile_channel is not None
            await asyncio.wait_for(auth_ready.wait(), timeout=10)
            for _ in range(20):
                if "remote_auth_ready" in statuses:
                    break
                await asyncio.sleep(0.05)
            assert "remote_auth_ready" in statuses
            challenge = desktop._remote_auth_challenge
            assert challenge is not None
            assert desktop._remote_auth_ticket
            assert remote_store.authenticate(
                session_id=challenge["session_id"],
                device_id="a" * 32,
                access_ticket=desktop._remote_auth_ticket,
                registry=registry,
            )
            mobile_channel.send(json.dumps({
                "type": "transport.ping",
                "nonce": "ci-smoke",
            }))
            await asyncio.wait_for(pong_received.wait(), timeout=10)
            assert "data_channel_open" in statuses

            # Exercise the real remote teardown path rather than relying only
            # on desktop.close() to revoke the session during test cleanup.
            await asyncio.wait_for(mobile.close(), timeout=5)
            for _ in range(40):
                if remote_store.state(challenge["session_id"]) == "unknown":
                    break
                await asyncio.sleep(0.05)
            assert remote_store.state(challenge["session_id"]) == "unknown"
            assert "data_channel_closed" in statuses or "closed" in statuses
        finally:
            desktop.close()
            if mobile.connectionState != "closed":
                await asyncio.wait_for(mobile.close(), timeout=5)
        assert remote_store.state(challenge["session_id"]) == "unknown"

    asyncio.run(scenario())

class _BufferedDataChannel:
    def __init__(self, buffered_amount=0):
        self.bufferedAmount = buffered_amount
        self.messages = []

    def send(self, message):
        self.messages.append(json.loads(message))


def test_webrtc_response_buffer_is_bounded_and_oversized_payload_is_replaced():
    channel = _BufferedDataChannel()
    _send_bounded_data_channel_response(channel, {"type": "pong"})
    assert channel.messages == [{"type": "remote.response", "response": {"type": "pong"}}]

    channel = _BufferedDataChannel(buffered_amount=64 * 1024)
    with pytest.raises(WebRtcCommandBridgeError, match="backpressure limit"):
        _send_bounded_data_channel_response(channel, {"type": "pong"})
    assert channel.messages == []

    channel = _BufferedDataChannel()
    _send_bounded_data_channel_response(channel, {"type": "schedules", "items": ["x" * 5000]})
    assert channel.messages == [{
        "type": "remote.response",
        "response": {
            "type": "error",
            "message": "Remote response exceeds the secure transport size limit",
        },
    }]


def test_command_queue_rejects_when_bridge_is_disabled_or_full():
    statuses = []
    disabled = DesktopWebRtcSession(
        outbound_signaling=queue.Queue(maxsize=2),
        desktop_id="d" * 32,
        mobile_device_id="a" * 32,
        session_id="e" * 32,
        enable_command_bridge=False,
        on_status=statuses.append,
    )
    disabled._remote_auth_completed = True
    disabled._remote_auth_ticket = "T" * 43
    disabled._command_requests = asyncio.Queue(maxsize=1)
    disabled._queue_remote_command({
        "type": "remote.command",
        "request": {"type": "ping"},
    })
    assert disabled._command_requests.empty()
    assert statuses[-1] == "remote_command_unauthorized"

    enabled = DesktopWebRtcSession(
        outbound_signaling=queue.Queue(maxsize=2),
        desktop_id="d" * 32,
        mobile_device_id="a" * 32,
        session_id="e" * 32,
        enable_command_bridge=True,
        on_status=statuses.append,
    )
    enabled._remote_auth_completed = True
    enabled._remote_auth_ticket = "T" * 43
    enabled._command_requests = asyncio.Queue(maxsize=1)
    enabled._command_requests.put_nowait({"already": "queued"})
    enabled._queue_remote_command({
        "type": "remote.command",
        "request": {"type": "ping"},
    })
    assert enabled._command_requests.qsize() == 1
    assert statuses[-1] == "remote_command_rejected"
\n