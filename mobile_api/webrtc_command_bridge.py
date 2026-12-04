"""Bounded adapter from an authenticated WebRTC peer to the local mobile API.

The loopback WebSocket remains the sole command authorization boundary. This
adapter never dispatches commands directly: every request is re-authenticated
by /ws using the short-lived, desktop-only RemoteSessionStore ticket and then
passes through the existing RBAC, rate-limit, approval, and audit path.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
from typing import Any, Callable
from urllib.parse import urlsplit

_MAX_FRAME_BYTES = 4096
_ALLOWED_REQUEST_TYPES = frozenset({
    "ping", "get_session_state", "list_schedules", "list_schedule_history",
    "user_message", "cancel_schedule", "undo_last", "approval_response",
})


class WebRtcCommandBridgeError(RuntimeError):
    """The local authenticated command bridge failed closed."""


def validate_loopback_websocket_url(value: str) -> str:
    """Accept only a plain ws:// loopback URL targeting the existing /ws API."""
    if not isinstance(value, str) or not value or len(value) > 512:
        raise WebRtcCommandBridgeError("Local WebSocket URL is invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port or 80
        host = parsed.hostname or ""
        address = ipaddress.ip_address(host) if host not in {"localhost"} else None
    except ValueError as error:
        raise WebRtcCommandBridgeError("Local WebSocket URL is invalid") from error
    if (
        parsed.scheme != "ws"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != "/ws"
        or not 1 <= port <= 65535
        or not (host == "localhost" or (address is not None and address.is_loopback))
    ):
        raise WebRtcCommandBridgeError("Command bridge must target the local loopback /ws endpoint")
    return value


def validate_remote_command(value: Any) -> dict[str, Any]:
    """Validate the narrow DataChannel request envelope before queueing it."""
    if (
        not isinstance(value, dict)
        or set(value) != {"type", "request"}
        or value.get("type") != "remote.command"
        or not isinstance(value.get("request"), dict)
    ):
        raise WebRtcCommandBridgeError("Remote command envelope is malformed")
    request = value["request"]
    message_type = request.get("type")
    if not isinstance(message_type, str) or message_type not in _ALLOWED_REQUEST_TYPES:
        raise WebRtcCommandBridgeError("Remote command type is not supported")
    try:
        encoded = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise WebRtcCommandBridgeError("Remote command is not valid JSON") from error
    if len(encoded) > _MAX_FRAME_BYTES:
        raise WebRtcCommandBridgeError("Remote command exceeds the DataChannel size limit")
    return request


class WebRtcCommandBridge:
    """One-session loopback WebSocket adapter with bounded request forwarding."""

    def __init__(
        self,
        *,
        local_ws_url: str,
        session_id: str,
        device_id: str,
        access_ticket: str,
    ) -> None:
        self.local_ws_url = validate_loopback_websocket_url(local_ws_url)
        if (
            not isinstance(session_id, str)
            or len(session_id) != 32
            or any(ch not in "0123456789abcdef" for ch in session_id)
            or not isinstance(device_id, str)
            or len(device_id) != 32
            or any(ch not in "0123456789abcdef" for ch in device_id)
            or not isinstance(access_ticket, str)
            or not 20 <= len(access_ticket) <= 128
        ):
            raise WebRtcCommandBridgeError("Remote session credentials are invalid")
        self._headers = {
            "x-voiceassistant-session-id": session_id,
            "x-voiceassistant-session-ticket": access_ticket,
            "x-voiceassistant-device-id": device_id,
        }

    async def run(
        self,
        *,
        requests: asyncio.Queue,
        send_response: Callable[[dict[str, Any]], None],
        stop_event: asyncio.Event,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        """Run until either peer closes; never expose ticket material to callers."""
        try:
            from websockets.legacy.client import connect
        except ImportError as error:
            raise WebRtcCommandBridgeError("The WebSocket client runtime is unavailable") from error

        def status(value: str) -> None:
            if on_status is not None:
                try:
                    on_status(value)
                except Exception:
                    pass

        async def send_requests(socket) -> None:
            while not stop_event.is_set():
                item = await requests.get()
                if item is None:
                    return
                request = validate_remote_command(item)
                await socket.send(json.dumps(request, separators=(",", ":"), ensure_ascii=False))

        async def receive_responses(socket) -> None:
            async for raw in socket:
                if not isinstance(raw, str):
                    raise WebRtcCommandBridgeError("Local API returned a non-text response")
                if len(raw.encode("utf-8")) > _MAX_FRAME_BYTES:
                    # Preserve the command channel with a bounded error rather
                    # than tearing down the entire remote session for a large
                    # schedules/history payload.
                    send_response({
                        "type": "error",
                        "message": "Local API response exceeds the secure transport size limit",
                    })
                    continue
                try:
                    response = json.loads(raw)
                except (TypeError, ValueError) as error:
                    raise WebRtcCommandBridgeError("Local API returned malformed JSON") from error
                if not isinstance(response, dict):
                    raise WebRtcCommandBridgeError("Local API response must be a JSON object")
                send_response(response)

        status("command_bridge_connecting")
        try:
            async with connect(
                self.local_ws_url,
                extra_headers=self._headers,
                max_size=64 * 1024,
                open_timeout=5,
                close_timeout=2,
                ping_interval=20,
                ping_timeout=20,
            ) as socket:
                status("command_bridge_connected")
                sender = asyncio.create_task(send_requests(socket))
                receiver = asyncio.create_task(receive_responses(socket))
                stopper = asyncio.create_task(stop_event.wait())
                done, pending = await asyncio.wait(
                    {sender, receiver, stopper},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    error = task.exception() if not task.cancelled() else None
                    if error is not None:
                        raise error
        except WebRtcCommandBridgeError:
            status("command_bridge_rejected")
            raise
        except Exception as error:
            status("command_bridge_disconnected")
            raise WebRtcCommandBridgeError("Authenticated local command bridge disconnected") from error
        finally:
            self._headers.clear()
            status("command_bridge_closed")
