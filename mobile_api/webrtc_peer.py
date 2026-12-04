"""Desktop WebRTC peer lifecycle for authenticated cross-network sessions.

The DataChannel supports diagnostic ping/pong, enrolled-device authorization,
and an opt-in bounded command bridge through the existing loopback /ws API.
It does not carry shell operations, screen capture, audio or video.
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import threading
import time
from typing import Any, Callable

from mobile_api.webrtc_command_bridge import (
    WebRtcCommandBridge,
    WebRtcCommandBridgeError,
    validate_remote_command,
)

_DATA_CHANNEL_LABEL = "voiceassistant.transport.v1"
_MAX_SDP_BYTES = 16 * 1024
_MAX_CHANNEL_MESSAGE_BYTES = 4096
_MAX_BUFFERED_CHANNEL_BYTES = 64 * 1024


class WebRtcPeerError(RuntimeError):
    """The desktop WebRTC peer could not be safely created or negotiated."""


def _send_bounded_data_channel_response(
    channel,
    response: dict[str, Any],
    *,
    on_backpressure: Callable[[], None] | None = None,
) -> None:
    """Send one bounded response without allowing an unbounded SCTP buffer."""
    frame = json.dumps(
        {"type": "remote.response", "response": response},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if len(frame.encode("utf-8")) > _MAX_CHANNEL_MESSAGE_BYTES:
        frame = json.dumps({
            "type": "remote.response",
            "response": {
                "type": "error",
                "message": "Remote response exceeds the secure transport size limit",
            },
        }, separators=(",", ":"))
    buffered = getattr(channel, "bufferedAmount", None)
    if type(buffered) is not int or buffered < 0:
        raise WebRtcCommandBridgeError("WebRTC DataChannel buffer state is unavailable")
    if buffered + len(frame.encode("utf-8")) > _MAX_BUFFERED_CHANNEL_BYTES:
        if on_backpressure is not None:
            on_backpressure()
        raise WebRtcCommandBridgeError("WebRTC DataChannel backpressure limit reached")
    channel.send(frame)


def _validate_ice_servers(value: Any, mobile_device_id: str) -> list[dict[str, Any]]:
    if (
        not isinstance(mobile_device_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", mobile_device_id)
        or not isinstance(value, list) or len(value) > 8
    ):
        raise WebRtcPeerError("ICE server configuration or mobile identity is invalid")
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict) or set(item) - {"urls", "username", "credential"}:
            raise WebRtcPeerError("ICE server entry contains unsupported fields")
        urls = item.get("urls")
        if isinstance(urls, str):
            urls = [urls]
        if (
            not isinstance(urls, list) or not 1 <= len(urls) <= 8
            or any(not isinstance(url, str) or len(url) > 512 for url in urls)
        ):
            raise WebRtcPeerError("ICE server URLs are invalid")
        for url in urls:
            scheme = url.split(":", 1)[0].lower() if ":" in url else ""
            if scheme not in {"stun", "stuns", "turn", "turns"}:
                raise WebRtcPeerError("ICE server URL scheme is not allowed")
        normalized = {"urls": urls}
        if any(url.lower().startswith(("turn:", "turns:")) for url in urls):
            username, credential = item.get("username"), item.get("credential")
            if (
                not isinstance(username, str) or not isinstance(credential, str)
                or not credential or len(credential) > 512
            ):
                raise WebRtcPeerError("TURN server requires bounded ephemeral credentials")
            match = re.fullmatch(r"([0-9]{10}):([0-9a-f]{32})", username)
            if (
                match is None or match.group(2) != mobile_device_id
                or int(match.group(1)) <= int(time.time())
                or int(match.group(1)) > int(time.time()) + 8 * 60 * 60 + 300
            ):
                raise WebRtcPeerError("TURN credentials are not ephemeral and bound to this mobile device")
            normalized.update({"username": username, "credential": credential})
        elif "username" in item or "credential" in item:
            raise WebRtcPeerError("STUN entries must not contain credentials")
        result.append(normalized)
    return result


class DesktopWebRtcSession:
    """Thread-hosted aiortc peer with bounded signaling and command queues.

    handle_signaling() accepts only already-verified envelope objects from
    DesktopRelaySignalingTransport. Remote commands require the separate
    enrolled-device proof and a desktop-only short-lived /ws access ticket.
    """

    def __init__(
        self,
        *,
        outbound_signaling: queue.Queue,
        desktop_id: str,
        mobile_device_id: str,
        session_id: str,
        ice_servers: list[dict[str, Any]] | None = None,
        remote_session_store=None,
        device_registry=None,
        on_status: Callable[[str], None] | None = None,
        local_ws_url: str | None = None,
        enable_command_bridge: bool = False,
    ) -> None:
        if (
            not isinstance(desktop_id, str) or not re.fullmatch(r"[0-9a-f]{32}", desktop_id)
            or not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-f]{32}", session_id)
        ):
            raise WebRtcPeerError("Invalid desktop or relay session identity")
        self._outbound = outbound_signaling
        self._desktop_id = desktop_id
        self._mobile_device_id = mobile_device_id
        self._session_id = session_id
        self._ice_servers = _validate_ice_servers(ice_servers or [], mobile_device_id)
        if (remote_session_store is None) != (device_registry is None):
            raise WebRtcPeerError("Remote-session store and device registry must be supplied together")
        self._remote_session_store = remote_session_store
        self._device_registry = device_registry
        self._remote_auth_challenge: dict[str, Any] | None = None
        self._remote_auth_ticket: str | None = None
        self._remote_auth_completed = False
        self._on_status = on_status
        self._local_ws_url = local_ws_url or os.environ.get(
            "VOICEASSISTANT_MOBILE_LOCAL_WS_URL", "ws://127.0.0.1:8765/ws"
        )
        self._enable_command_bridge = bool(enable_command_bridge)
        self._command_requests: asyncio.Queue | None = None
        self._bridge_stop: asyncio.Event | None = None
        self._bridge_task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._incoming: asyncio.Queue | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._pc = None
        self._channel = None

    def _status(self, value: str) -> None:
        if self._on_status is not None:
            try:
                self._on_status(value)
            except Exception:
                pass

    def start(self, timeout: float = 20.0) -> None:
        if self._thread is not None:
            raise WebRtcPeerError("WebRTC session has already been started")
        self._thread = threading.Thread(
            target=self._thread_main,
            name="VoiceAssistantWebRtcPeer",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout=max(1.0, min(timeout, 60.0))):
            self.close()
            raise WebRtcPeerError("WebRTC peer initialization timed out")
        if self._startup_error is not None:
            raise WebRtcPeerError(str(self._startup_error)) from self._startup_error

    def handle_signaling(self, envelope: dict[str, Any]) -> None:
        if (
            not isinstance(envelope, dict)
            or envelope.get("sender_id") != self._mobile_device_id
            or envelope.get("recipient_id") != self._desktop_id
            or envelope.get("session_id") != self._session_id
            or envelope.get("message_type") not in {"sdp.answer", "ice.complete"}
        ):
            raise WebRtcPeerError("Unsupported, misbound, or unverified WebRTC signaling message")
        if self._stop.is_set() or self._loop is None or self._incoming is None:
            raise WebRtcPeerError("WebRTC peer is not accepting signaling")
        self._loop.call_soon_threadsafe(self._enqueue_incoming, envelope)

    def _enqueue_incoming(self, envelope: dict[str, Any]) -> None:
        if self._incoming is None:
            self._status("signaling_not_ready")
            return
        try:
            self._incoming.put_nowait(envelope)
        except asyncio.QueueFull:
            self._status("signaling_queue_full")
            self._stop.set()

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._run())
        except BaseException as error:
            self._startup_error = error
            self._ready.set()
            self._status("failed")
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()
            except Exception:
                pass
            self._loop = None

    def _queue_signaling(self, message_type: str, payload: dict[str, Any]) -> None:
        try:
            self._outbound.put_nowait((message_type, payload))
        except queue.Full as error:
            raise WebRtcPeerError("Relay signaling queue is full") from error

    async def _run(self) -> None:
        try:
            from aiortc import (
                RTCConfiguration,
                RTCIceServer,
                RTCPeerConnection,
                RTCSessionDescription,
            )
        except ImportError as error:
            raise WebRtcPeerError("Install the aiortc WebRTC runtime before starting a relay peer") from error

        servers = [
            RTCIceServer(
                urls=item["urls"],
                username=item.get("username"),
                credential=item.get("credential"),
            )
            for item in self._ice_servers
        ]
        self._incoming = asyncio.Queue(maxsize=64)
        self._command_requests = asyncio.Queue(maxsize=32)
        self._bridge_stop = asyncio.Event()
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=servers))
        self._pc = pc
        channel = pc.createDataChannel(_DATA_CHANNEL_LABEL, ordered=True)
        self._channel = channel

        @pc.on("connectionstatechange")
        async def on_connection_state_change():
            state = pc.connectionState
            self._status("connected" if state == "connected" else state)
            if state in {"failed", "closed"}:
                self._stop.set()
                if self._bridge_stop is not None:
                    self._bridge_stop.set()

        @pc.on("iceconnectionstatechange")
        async def on_ice_state_change():
            self._status("ice_" + pc.iceConnectionState)

        @channel.on("open")
        def on_channel_open():
            self._status("data_channel_open")
            if self._remote_session_store is None:
                return
            try:
                challenge = self._remote_session_store.create_challenge(
                    self._mobile_device_id, self._device_registry,
                    challenge_ttl_seconds=90, session_ttl_seconds=4 * 60 * 60,
                )
                self._remote_auth_challenge = challenge
                channel.send(json.dumps({"type": "remote.auth.challenge", **challenge}, separators=(",", ":")))
                self._status("remote_auth_challenge_sent")
            except Exception:
                self._status("remote_auth_challenge_failed")
                self._stop.set()

        @channel.on("close")
        def on_channel_close():
            self._status("data_channel_closed")
            self._stop.set()
            if self._bridge_stop is not None:
                self._bridge_stop.set()

        @channel.on("message")
        def on_channel_message(message):
            if not isinstance(message, str) or len(message.encode("utf-8")) > _MAX_CHANNEL_MESSAGE_BYTES:
                self._status("data_channel_invalid_message")
                return
            try:
                value = json.loads(message)
            except (ValueError, TypeError):
                self._status("data_channel_invalid_message")
                return
            if not isinstance(value, dict) or not isinstance(value.get("type"), str):
                self._status("data_channel_message_rejected")
                return
            if value["type"] == "transport.ping" and set(value) == {"type", "nonce"} and isinstance(value["nonce"], str) and len(value["nonce"]) <= 128:
                channel.send(json.dumps({"type": "transport.pong", "nonce": value["nonce"]}, separators=(",", ":")))
            elif value["type"] == "transport.pong" and set(value) == {"type", "nonce"}:
                self._status("transport_ping_received")
            elif value["type"] == "remote.auth.proof":
                self._complete_remote_authentication(value, channel)
            elif value["type"] == "remote.command":
                self._queue_remote_command(value)
            else:
                self._status("data_channel_message_rejected")

        self._status("creating_offer")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        local = pc.localDescription
        if local is None or not isinstance(local.sdp, str) or len(local.sdp.encode("utf-8")) > _MAX_SDP_BYTES:
            raise WebRtcPeerError("Generated WebRTC offer exceeds the signaling size limit")
        self._queue_signaling("sdp.offer", {
            "type": local.type,
            "sdp": local.sdp,
        })
        self._ready.set()
        self._status("offer_sent")
        if not self._ice_servers:
            self._status("ice_servers_not_configured")

        try:
            while not self._stop.is_set():
                try:
                    envelope = await asyncio.wait_for(self._incoming.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                message_type = envelope.get("message_type")
                if message_type == "ice.complete":
                    continue
                payload = envelope.get("payload")
                if (
                    message_type != "sdp.answer"
                    or not isinstance(payload, dict)
                    or set(payload) != {"type", "sdp"}
                    or payload.get("type") != "answer"
                    or not isinstance(payload.get("sdp"), str)
                    or len(payload["sdp"].encode("utf-8")) > _MAX_SDP_BYTES
                ):
                    raise WebRtcPeerError("Mobile SDP answer is malformed or exceeds its limit")
                if pc.remoteDescription is not None:
                    raise WebRtcPeerError("A second SDP answer was received for this session")
                await pc.setRemoteDescription(
                    RTCSessionDescription(sdp=payload["sdp"], type="answer")
                )
                self._status("answer_applied")
        finally:
            if self._bridge_stop is not None:
                self._bridge_stop.set()
            if self._bridge_task is not None:
                self._bridge_task.cancel()
                await asyncio.gather(self._bridge_task, return_exceptions=True)
                self._bridge_task = None
            # Revoke the desktop-only ticket even when the optional command
            # bridge was disabled or the peer failed before it could start.
            challenge = self._remote_auth_challenge
            if challenge is not None and self._remote_session_store is not None:
                self._remote_session_store.revoke_session(challenge["session_id"])
            self._remote_auth_challenge = None
            self._remote_auth_ticket = None
            self._remote_auth_completed = False
            await pc.close()
            self._pc = None
            self._channel = None
            self._status("closed")

    def _complete_remote_authentication(self, value: dict[str, Any], channel) -> None:
        challenge = self._remote_auth_challenge
        store = self._remote_session_store
        if challenge is None or store is None or self._remote_auth_completed:
            self._status("remote_auth_rejected")
            return
        required = {"type", "protocol_version", "session_id", "device_id", "challenge", "issued_at_ms", "signature"}
        if (set(value) != required or type(value.get("protocol_version")) is not int or value.get("protocol_version") != 1
                or value.get("session_id") != challenge.get("session_id")
                or value.get("device_id") != self._mobile_device_id
                or value.get("challenge") != challenge.get("challenge")
                or type(value.get("issued_at_ms")) is not int
                or not isinstance(value.get("signature"), str)):
            self._status("remote_auth_rejected")
            store.revoke_session(challenge["session_id"])
            self._remote_auth_challenge = None
            return
        try:
            result = store.complete_challenge(
                session_id=value["session_id"], device_id=value["device_id"],
                challenge=value["challenge"], issued_at_ms=value["issued_at_ms"],
                signature=value["signature"], registry=self._device_registry,
            )
        except Exception:
            self._status("remote_auth_rejected")
            store.revoke_session(challenge["session_id"])
            self._remote_auth_challenge = None
            return
        try:
            channel.send(json.dumps({
                "type": "remote.auth.ready",
                "session_id": result["session_id"],
                "expires_at_ms": result["expires_at_ms"],
            }, separators=(",", ":")))
        except Exception:
            store.revoke_session(result["session_id"])
            self._status("remote_auth_delivery_failed")
            self._remote_auth_challenge = None
            return
        self._remote_auth_completed = True
        self._remote_auth_ticket = result["access_ticket"]
        self._status("remote_auth_ready")
        if self._enable_command_bridge:
            if self._bridge_task is not None:
                self._bridge_task.cancel()
            try:
                self._bridge_task = asyncio.get_running_loop().create_task(
                    self._run_command_bridge(channel)
                )
            except RuntimeError:
                self._status("command_bridge_not_started")

    def _queue_remote_command(self, value: dict[str, Any]) -> None:
        if (
            not self._enable_command_bridge
            or not self._remote_auth_completed
            or self._remote_auth_ticket is None
            or self._command_requests is None
        ):
            self._status("remote_command_unauthorized")
            return
        try:
            validate_remote_command(value)
            self._command_requests.put_nowait(value)
        except (WebRtcCommandBridgeError, asyncio.QueueFull):
            self._status("remote_command_rejected")

    async def _run_command_bridge(self, channel) -> None:
        ticket = self._remote_auth_ticket
        challenge = self._remote_auth_challenge
        requests = self._command_requests
        stop_event = self._bridge_stop
        if (
            ticket is None or challenge is None or requests is None
            or stop_event is None
        ):
            self._status("command_bridge_not_authorized")
            return
        try:
            adapter = WebRtcCommandBridge(
                local_ws_url=self._local_ws_url,
                session_id=challenge["session_id"],
                device_id=self._mobile_device_id,
                access_ticket=ticket,
            )
            def send_response(response: dict[str, Any]) -> None:
                _send_bounded_data_channel_response(
                    channel,
                    response,
                    on_backpressure=lambda: self._status("remote_response_backpressure"),
                )

            await adapter.run(
                requests=requests,
                send_response=send_response,
                stop_event=stop_event,
                on_status=self._status,
            )
        except WebRtcCommandBridgeError:
            self._status("command_bridge_failed")
        finally:
            self._remote_auth_ticket = None
            if self._remote_session_store is not None:
                self._remote_session_store.revoke_session(challenge["session_id"])
            self._remote_auth_completed = False
            self._status("remote_session_ended")
            # A bridge failure is terminal for this peer: do not leave the
            # mobile UI believing an authorized command channel is still live.
            self._stop.set()

    def close(self, timeout: float = 10.0) -> None:
        self._stop.set()
        loop = self._loop
        bridge_stop = self._bridge_stop
        if loop is not None and bridge_stop is not None and loop.is_running():
            loop.call_soon_threadsafe(bridge_stop.set)
        challenge = self._remote_auth_challenge
        if challenge is not None and self._remote_session_store is not None:
            self._remote_session_store.revoke_session(challenge["session_id"])
            self._remote_auth_challenge = None
        self._remote_auth_ticket = None
        loop = self._loop
        peer = self._pc
        if loop is not None and peer is not None and loop.is_running():
            try:
                close_future = asyncio.run_coroutine_threadsafe(peer.close(), loop)
                close_future.result(timeout=max(0.1, min(timeout / 2, 5.0)))
            except Exception:
                self._status("peer_close_requested")
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.1, min(timeout, 30.0)))
            if thread.is_alive():
                self._status("close_timeout")
