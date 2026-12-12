"""Desktop-side WebRTC peer for authenticated mobile remote sessions.

This module handles only SDP/ICE negotiation and a transport-only DataChannel.
It deliberately does not dispatch remote commands until the independent
ephemeral-key handshake and AEAD command protocol are implemented.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable

from mobile_api.ice_config import build_ice_server_config
from mobile_api.remote_channel_frame import RemoteChannelFrameCodec, RemoteChannelFrameError
from mobile_api.remote_channel_handshake import (
    DesktopRemoteChannelHandshake,
    RemoteChannelHandshakeError,
)
from mobile_api.signaling import (
    MAX_ENVELOPE_BYTES,
    ReplayGuard,
    SignalingEnvelopeError,
    create_signed_envelope,
    verify_mobile_signaling_envelope,
)

logger = logging.getLogger("voiceassistant.desktop_webrtc")
_MAX_SDP_BYTES = 48 * 1024
_MAX_CANDIDATE_BYTES = 4096
_MAX_PENDING_CANDIDATES = 128
_DATA_CHANNEL_LABEL = "voiceassistant-control-v1"
_CHANNEL_HANDSHAKE_TIMEOUT_SECONDS = 15


def parse_ice_candidate(payload: Any):
    """Parse the strict mobile candidate schema into aiortc's candidate model."""
    if not isinstance(payload, dict) or set(payload) != {
        "candidate", "sdp_mid", "sdp_m_line_index",
    }:
        raise ValueError("ICE candidate payload has an invalid shape")
    candidate_text = payload["candidate"]
    mid = payload["sdp_mid"]
    line_index = payload["sdp_m_line_index"]
    if (
        not isinstance(candidate_text, str)
        or not candidate_text.startswith("candidate:")
        or len(candidate_text) > _MAX_CANDIDATE_BYTES
        or (mid is not None and (not isinstance(mid, str) or len(mid) > 256))
        or (line_index is not None and (type(line_index) is not int or not 0 <= line_index <= 255))
    ):
        raise ValueError("ICE candidate fields are invalid")
    if mid is None and line_index is None:
        raise ValueError("ICE candidate must identify its media section")
    try:
        from aiortc.sdp import candidate_from_sdp
        candidate = candidate_from_sdp(candidate_text.split(":", 1)[1])
    except Exception as error:
        raise ValueError("ICE candidate syntax is invalid") from error
    if (
        candidate.component != 1
        or candidate.protocol.lower() not in {"udp", "tcp"}
        or type(candidate.port) is not int
        or not 1 <= candidate.port <= 65535
        or candidate.type not in {"host", "srflx", "prflx", "relay"}
    ):
        raise ValueError("ICE candidate attributes are not supported")
    candidate.sdpMid = mid
    candidate.sdpMLineIndex = line_index
    return candidate


def build_aiortc_configuration(device_id: str, *, environ=None, now_seconds=None):
    """Convert the same server-side ICE policy into aiortc's configuration."""
    try:
        from aiortc import RTCConfiguration, RTCIceServer
    except ImportError as error:
        raise RuntimeError(
            "Desktop WebRTC dependencies are missing; install requirements.txt"
        ) from error
    config = build_ice_server_config(
        device_id, environ=environ, now_seconds=now_seconds,
    )
    servers = []
    for item in config["ice_servers"]:
        servers.append(RTCIceServer(
            urls=item["urls"],
            username=item.get("username"),
            credential=item.get("credential"),
        ))
    if not servers:
        raise RuntimeError("No usable STUN/TURN servers are configured")
    return RTCConfiguration(iceServers=servers)


class DesktopWebRtcPeer:
    def __init__(
        self, *, session_id: str, device_id: str, signaling_peer,
        session_store, device_registry, identity_store, environ=None,
    ) -> None:
        self.session_id = session_id
        self.device_id = device_id
        self.signaling_peer = signaling_peer
        self.session_store = session_store
        self.device_registry = device_registry
        self.identity_store = identity_store
        self.environ = environ
        self._peer_connection = None
        self._data_channel = None
        self._replay_guard = ReplayGuard(max_entries=1024)
        self._out_sequence = 0
        self._pending_candidates = []
        self._closed = False
        self._remote_description_set = False
        self._channel_protocol_state = "awaiting_client_hello"
        self._channel_handshake = None
        self._channel_handshake_id = None
        self._inbound_frame_codec = None
        self._outbound_frame_codec = None
        # asyncio.Lock is fair: concurrently scheduled DataChannel callbacks
        # acquire it in arrival order, so handshake state and AEAD counters
        # cannot be advanced by overlapping message handlers.
        self._channel_message_lock = asyncio.Lock()
        self._channel_handshake_timeout_task = None
        self._connection_recovery_task = None

    def _authorized(self) -> bool:
        return self.session_store.authorize_desktop(
            session_id=self.session_id,
            device_id=self.device_id,
            registry=self.device_registry,
        )

    async def run(self) -> None:
        try:
            if not self._authorized():
                raise PermissionError("The device-bound remote session is no longer active")
            self._peer_connection = self._create_peer_connection()
            self._peer_connection.on("datachannel", self._on_data_channel)
            self._peer_connection.on("connectionstatechange", self._on_connection_state)
            while not self._closed:
                raw = await self.signaling_peer.receive_text()
                if not self._authorized():
                    raise PermissionError("The remote session was revoked")
                if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_ENVELOPE_BYTES:
                    raise ValueError("Signaling envelope exceeds its size limit")
                envelope = json.loads(raw)
                identity = self.identity_store.status()
                verified = verify_mobile_signaling_envelope(
                    envelope,
                    registry=self.device_registry,
                    expected_recipient_id=identity["identity_id"],
                    expected_session_id=self.session_id,
                    replay_guard=self._replay_guard,
                    now_ms=int(time.time() * 1000),
                )
                if verified["sender_id"] != self.device_id:
                    raise SignalingEnvelopeError("Mobile signaling sender does not match the active device")
                await self._handle_verified_message(
                    verified["message_type"], verified["payload"],
                )
        finally:
            await self.close()

    def _create_peer_connection(self):
        try:
            from aiortc import RTCPeerConnection
        except ImportError as error:
            raise RuntimeError(
                "Desktop WebRTC dependencies are missing; install requirements.txt"
            ) from error
        configuration = build_aiortc_configuration(
            self.device_id, environ=self.environ,
        )
        return RTCPeerConnection(configuration=configuration)

    async def _handle_verified_message(self, message_type: str, payload: dict) -> None:
        if message_type == "session.end":
            self._closed = True
            return
        if message_type == "sdp.offer":
            await self._handle_offer(payload)
            return
        if message_type == "ice.candidate":
            candidate = parse_ice_candidate(payload)
            if self._peer_connection is None:
                raise RuntimeError("ICE candidate arrived before the peer connection was initialized")
            if not self._remote_description_set:
                if len(self._pending_candidates) >= _MAX_PENDING_CANDIDATES:
                    raise ValueError("Too many ICE candidates arrived before SDP offer")
                self._pending_candidates.append(candidate)
            else:
                await self._peer_connection.addIceCandidate(candidate)
            return
        raise SignalingEnvelopeError("Unsupported desktop WebRTC signaling message")

    async def _handle_offer(self, payload: dict) -> None:
        if self._peer_connection is None or self._peer_connection.remoteDescription is not None:
            raise ValueError("Only one initial SDP offer is accepted for this session")
        if not isinstance(payload, dict) or set(payload) != {"type", "sdp"}:
            raise ValueError("SDP offer payload has an invalid shape")
        sdp = payload["sdp"]
        if payload["type"] != "offer" or not isinstance(sdp, str) or not sdp or len(sdp.encode("utf-8")) > _MAX_SDP_BYTES:
            raise ValueError("SDP offer is malformed or too large")
        from aiortc import RTCSessionDescription
        await self._peer_connection.setRemoteDescription(
            RTCSessionDescription(sdp=sdp, type="offer"),
        )
        self._remote_description_set = True
        for candidate in self._pending_candidates:
            await self._peer_connection.addIceCandidate(candidate)
        self._pending_candidates.clear()

        answer = await self._peer_connection.createAnswer()
        await self._peer_connection.setLocalDescription(answer)
        local = self._peer_connection.localDescription
        if local is None or not local.sdp or len(local.sdp.encode("utf-8")) > _MAX_SDP_BYTES:
            raise ValueError("Generated SDP answer is invalid or too large")
        await self._send_signed(
            "sdp.answer", {"type": "answer", "sdp": local.sdp},
        )

    def _on_data_channel(self, channel) -> None:
        if (
            self._closed
            or channel.label != _DATA_CHANNEL_LABEL
            or channel.ordered is not True
            or self._data_channel is not None
        ):
            channel.close()
            return
        self._data_channel = channel
        self._channel_handshake_timeout_task = asyncio.create_task(
            self._watch_channel_handshake_timeout(channel),
        )

        @channel.on("message")
        def _handle_authenticated_channel_message(message):
            # aiortc invokes event handlers on the peer's event loop. Keep all
            # protocol transitions serialized by this task and fail closed.
            asyncio.create_task(self._handle_channel_message(channel, message))

    async def _watch_channel_handshake_timeout(self, channel) -> None:
        try:
            await asyncio.sleep(_CHANNEL_HANDSHAKE_TIMEOUT_SECONDS)
            if (
                channel is self._data_channel
                and not self._closed
                and self._channel_protocol_state != "established"
            ):
                logger.warning("Remote DataChannel handshake timed out")
                self._channel_protocol_state = "failed"
                self._closed = True
                channel.close()
                await self.signaling_peer.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Remote DataChannel handshake timeout cleanup failed")
            self._closed = True
            self._channel_protocol_state = "failed"
            try:
                await self.signaling_peer.close()
            except Exception:
                pass

    async def _handle_channel_message(self, channel, message) -> None:
        async with self._channel_message_lock:
            await self._process_channel_message(channel, message)

    async def _process_channel_message(self, channel, message) -> None:
        try:
            if self._closed or channel is not self._data_channel or not self._authorized():
                raise PermissionError("The remote session is no longer authorized")
            if self._channel_protocol_state == "awaiting_client_hello":
                if not isinstance(message, str) or len(message.encode("utf-8")) > 4096:
                    raise RemoteChannelHandshakeError("Expected a bounded client_hello text message")
                try:
                    hello = json.loads(message)
                except (TypeError, ValueError) as error:
                    raise RemoteChannelHandshakeError("Client hello is not valid JSON") from error
                if not self._authorized():
                    raise PermissionError("The remote session was revoked during handshake")
                self._channel_handshake = DesktopRemoteChannelHandshake(
                    session_id=self.session_id,
                    device_id=self.device_id,
                    identity_store=self.identity_store,
                    device_registry=self.device_registry,
                )
                result = self._channel_handshake.accept_client_hello(hello)
                self._channel_handshake_id = result.handshake_id
                if not self._authorized():
                    raise PermissionError("The remote session was revoked during handshake")
                self._inbound_frame_codec = RemoteChannelFrameCodec(
                    key=result.mobile_to_desktop_key, direction=0,
                )
                self._outbound_frame_codec = RemoteChannelFrameCodec(
                    key=result.desktop_to_mobile_key, direction=1,
                )
                self._channel_protocol_state = "awaiting_client_finish"
                channel.send(json.dumps(
                    result.response, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                ))
                return

            if self._channel_protocol_state == "awaiting_client_finish":
                if not isinstance(message, bytes) or self._inbound_frame_codec is None:
                    raise RemoteChannelFrameError("Expected an encrypted client_finish frame")
                if not self._authorized():
                    raise PermissionError("The remote session was revoked before client_finish")
                decoded = self._inbound_frame_codec.decode(message)
                try:
                    finish = json.loads(decoded.plaintext.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as error:
                    raise RemoteChannelFrameError("Encrypted client_finish payload is malformed") from error
                if (
                    not isinstance(finish, dict)
                    or set(finish) != {"type", "handshake_id"}
                    or finish.get("type") != "client_finish"
                    or finish.get("handshake_id") != self._channel_handshake_id
                ):
                    raise RemoteChannelFrameError("Encrypted client_finish confirmation is invalid")
                if not self._authorized():
                    raise PermissionError("The remote session was revoked before server_finish")
                response = self._outbound_frame_codec.encode(json.dumps(
                    {"type": "server_finish", "handshake_id": self._channel_handshake_id},
                    sort_keys=True, separators=(",", ":"),
                ).encode("utf-8"))
                self._channel_protocol_state = "awaiting_client_ack"
                channel.send(response)
                return

            if self._channel_protocol_state == "awaiting_client_ack":
                if not isinstance(message, bytes) or self._inbound_frame_codec is None:
                    raise RemoteChannelFrameError("Expected an encrypted client_ack frame")
                if not self._authorized():
                    raise PermissionError("The remote session was revoked before client_ack")
                decoded = self._inbound_frame_codec.decode(message)
                try:
                    acknowledgement = json.loads(decoded.plaintext.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as error:
                    raise RemoteChannelFrameError("Encrypted client_ack payload is malformed") from error
                if (
                    not isinstance(acknowledgement, dict)
                    or set(acknowledgement) != {"type", "handshake_id"}
                    or acknowledgement.get("type") != "client_ack"
                    or acknowledgement.get("handshake_id") != self._channel_handshake_id
                ):
                    raise RemoteChannelFrameError("Encrypted client_ack confirmation is invalid")
                if not self._authorized():
                    raise PermissionError("The remote session was revoked before channel establishment")
                self._channel_protocol_state = "established"
                timeout_task = self._channel_handshake_timeout_task
                self._channel_handshake_timeout_task = None
                if timeout_task is not None:
                    timeout_task.cancel()
                return

            if self._channel_protocol_state == "established":
                if not isinstance(message, bytes) or self._inbound_frame_codec is None:
                    raise RemoteChannelFrameError("Only authenticated AEAD frames are accepted")
                if not self._authorized():
                    raise PermissionError("The remote session was revoked before frame processing")
                decoded = self._inbound_frame_codec.decode(message)
                # Secure transport is established, but application commands
                # remain disabled until command authorization and human approval.
                logger.info(
                    "Authenticated remote-channel application frame discarded",
                    extra={"session_id": self.session_id, "sequence": decoded.sequence},
                )
                return
            raise RemoteChannelFrameError("Remote-channel protocol state is invalid")
        except (PermissionError, RemoteChannelHandshakeError, RemoteChannelFrameError, ValueError) as error:
            logger.warning("Remote DataChannel protocol rejected input: %s", error)
            if channel is self._data_channel:
                channel.close()
            self._channel_protocol_state = "failed"
            self._closed = True
            asyncio.create_task(self.signaling_peer.close())
        except Exception:
            logger.exception("Unexpected remote DataChannel protocol failure")
            if channel is self._data_channel:
                channel.close()
            self._channel_protocol_state = "failed"
            self._closed = True
            asyncio.create_task(self.signaling_peer.close())

    def _on_connection_state(self) -> None:
        if self._peer_connection is None or self._closed:
            return
        state = self._peer_connection.connectionState
        if state == "connected":
            task = self._connection_recovery_task
            self._connection_recovery_task = None
            if task is not None:
                task.cancel()
            return
        if state == "disconnected":
            if self._connection_recovery_task is None:
                self._connection_recovery_task = asyncio.create_task(
                    self._expire_disconnected_connection(),
                )
            return
        if state in {"failed", "closed"}:
            self._closed = True
            asyncio.create_task(self.signaling_peer.close())

    async def _expire_disconnected_connection(self) -> None:
        try:
            await asyncio.sleep(8)
            peer = self._peer_connection
            if peer is not None and peer.connectionState == "disconnected" and not self._closed:
                logger.warning("Desktop WebRTC connection did not recover within grace period")
                self._closed = True
                await self.signaling_peer.close()
        except asyncio.CancelledError:
            raise
        finally:
            if self._connection_recovery_task is asyncio.current_task():
                self._connection_recovery_task = None

    async def _send_signed(self, message_type: str, payload: dict) -> None:
        if self._closed or not self._authorized():
            raise PermissionError("The remote session is no longer authorized")
        identity = self.identity_store.status()
        if not identity.get("initialized"):
            raise RuntimeError("Desktop signing identity is unavailable")
        self._out_sequence += 1
        envelope = create_signed_envelope(
            sender_id=identity["identity_id"],
            recipient_id=self.device_id,
            session_id=self.session_id,
            sequence=self._out_sequence,
            message_type=message_type,
            payload=payload,
            sign=self.identity_store.sign,
        )
        await self.signaling_peer.send_text(
            json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        )

    async def close(self) -> None:
        if self._closed and self._peer_connection is None:
            return
        self._closed = True
        recovery_task = self._connection_recovery_task
        self._connection_recovery_task = None
        if recovery_task is not None and recovery_task is not asyncio.current_task():
            recovery_task.cancel()
        timeout_task = self._channel_handshake_timeout_task
        self._channel_handshake_timeout_task = None
        if timeout_task is not None and timeout_task is not asyncio.current_task():
            timeout_task.cancel()
        channel = self._data_channel
        self._data_channel = None
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass
        peer = self._peer_connection
        self._peer_connection = None
        if peer is not None:
            try:
                await peer.close()
            except Exception:
                logger.exception("Desktop WebRTC peer close failed")
        self._pending_candidates.clear()
        self._channel_protocol_state = "closed"
        self._channel_handshake = None
        self._inbound_frame_codec = None
        self._outbound_frame_codec = None
        try:
            await self.signaling_peer.close()
        except Exception:
            pass


async def run_desktop_webrtc_peer(
    *, session_id: str, device_id: str, attach_local_peer: Callable,
    session_store, device_registry, identity_store, environ=None,
) -> None:
    """Attach through the existing authenticated relay, then negotiate WebRTC."""
    if not session_store.authorize_desktop(
        session_id=session_id, device_id=device_id, registry=device_registry,
    ):
        raise PermissionError("An active device-bound remote session is required")
    signaling_peer = await attach_local_peer(session_id, device_id)
    if signaling_peer is None:
        raise RuntimeError("Could not attach the local desktop signaling peer")
    peer = DesktopWebRtcPeer(
        session_id=session_id,
        device_id=device_id,
        signaling_peer=signaling_peer,
        session_store=session_store,
        device_registry=device_registry,
        identity_store=identity_store,
        environ=environ,
    )
    await peer.run()
