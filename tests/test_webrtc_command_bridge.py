from __future__ import annotations

import asyncio
import json

import pytest
from websockets.legacy.server import serve

from mobile_api.webrtc_command_bridge import (
    WebRtcCommandBridge,
    WebRtcCommandBridgeError,
    validate_loopback_websocket_url,
    validate_remote_command,
)


@pytest.mark.parametrize("url", [
    "ws://127.0.0.1:8765/ws",
    "ws://localhost/ws",
    "ws://[::1]:8765/ws",
])
def test_accepts_only_loopback_websocket_endpoint_shapes(url):
    assert validate_loopback_websocket_url(url) == url


@pytest.mark.parametrize("url", [
    "wss://127.0.0.1:8765/ws",
    "ws://example.com:8765/ws",
    "ws://127.0.0.1:8765/other",
    "ws://127.0.0.1:8765/ws?token=secret",
    "ws://user:password@127.0.0.1:8765/ws",
    "http://127.0.0.1:8765/ws",
])
def test_rejects_non_loopback_or_ambiguous_websocket_urls(url):
    with pytest.raises(WebRtcCommandBridgeError):
        validate_loopback_websocket_url(url)


def test_remote_command_validation_is_allowlisted_and_bounded():
    assert validate_remote_command({
        "type": "remote.command",
        "request": {"type": "user_message", "text": "hello"},
    }) == {"type": "user_message", "text": "hello"}

    for value in (
        {"type": "remote.command", "request": {"type": "shell"}},
        {"type": "remote.command", "request": {"type": "user_message"}, "ticket": "leak"},
        {"type": "remote.command", "request": {"type": "user_message", "text": "x" * 5000}},
        {"type": "remote.command", "request": {"type": "user_message", "bad": object()}},
    ):
        with pytest.raises(WebRtcCommandBridgeError):
            validate_remote_command(value)


def test_bridge_uses_ticket_only_on_loopback_and_forwards_existing_api_frames():
    async def scenario():
        received_headers = {}
        response_received = asyncio.Event()
        server_requests = []

        async def handler(socket, _path):
            received_headers.update(dict(socket.request_headers))
            await socket.send(json.dumps({"type": "connected", "conn_id": "local-1"}))
            await socket.send(json.dumps({"type": "schedules", "jobs": ["x" * 5000]}))
            raw = await socket.recv()
            server_requests.append(json.loads(raw))
            await socket.send(json.dumps({"type": "pong"}))
            response_received.set()
            await socket.wait_closed()

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            bridge = WebRtcCommandBridge(
                local_ws_url=f"ws://127.0.0.1:{port}/ws",
                session_id="a" * 32,
                device_id="b" * 32,
                access_ticket="T" * 43,
            )
            requests = asyncio.Queue(maxsize=4)
            responses = []
            stop = asyncio.Event()
            task = asyncio.create_task(bridge.run(
                requests=requests,
                send_response=responses.append,
                stop_event=stop,
            ))
            for _ in range(50):
                if responses:
                    break
                await asyncio.sleep(0.02)
            await requests.put({
                "type": "remote.command",
                "request": {"type": "ping"},
            })
            await asyncio.wait_for(response_received.wait(), timeout=3)
            stop.set()
            await asyncio.wait_for(task, timeout=3)

        assert received_headers["x-voiceassistant-session-id"] == "a" * 32
        assert received_headers["x-voiceassistant-device-id"] == "b" * 32
        assert received_headers["x-voiceassistant-session-ticket"] == "T" * 43
        assert server_requests == [{"type": "ping"}]
        assert {"type": "connected", "conn_id": "local-1"} in responses
        assert {
            "type": "error",
            "message": "Local API response exceeds the secure transport size limit",
        } in responses
        assert {"type": "pong"} in responses

    asyncio.run(scenario())


def test_bridge_rejects_invalid_remote_session_credentials():
    with pytest.raises(WebRtcCommandBridgeError):
        WebRtcCommandBridge(
            local_ws_url="ws://127.0.0.1:8765/ws",
            session_id="invalid",
            device_id="b" * 32,
            access_ticket="T" * 43,
        )
