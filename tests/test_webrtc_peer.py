from __future__ import annotations

import asyncio
import json
import queue
import time

import pytest

from mobile_api.webrtc_peer import (
    DesktopWebRtcSession,
    WebRtcPeerError,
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
        desktop = DesktopWebRtcSession(
            outbound_signaling=outbound,
            desktop_id="d" * 32,
            mobile_device_id="a" * 32,
            session_id="e" * 32,
            ice_servers=[],
            on_status=statuses.append,
        )
        mobile = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        channel_open = asyncio.Event()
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
            mobile_channel.send(json.dumps({
                "type": "transport.ping",
                "nonce": "ci-smoke",
            }))
            await asyncio.wait_for(pong_received.wait(), timeout=10)
            assert "data_channel_open" in statuses
        finally:
            desktop.close()
            await asyncio.wait_for(mobile.close(), timeout=5)

    asyncio.run(scenario())
