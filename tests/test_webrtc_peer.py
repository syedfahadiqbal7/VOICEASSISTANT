from __future__ import annotations

import asyncio
import json
import queue

import pytest

from mobile_api.webrtc_peer import (
    DesktopWebRtcSession,
    WebRtcPeerError,
    _validate_ice_servers,
)


def test_ice_server_validation_requires_ephemeral_turn_credentials():
    assert _validate_ice_servers([
        {"urls": ["stun:stun.example.net:3478"]},
        {
            "urls": ["turn:turn.example.net:3478"],
            "username": "expiry:device",
            "credential": "short-lived",
        },
    ])[1]["username"] == "expiry:device"

    with pytest.raises(WebRtcPeerError, match="TURN"):
        _validate_ice_servers([{"urls": "turn:turn.example.net:3478"}])
    with pytest.raises(WebRtcPeerError, match="scheme"):
        _validate_ice_servers([{"urls": "https://stun.example.net"}])


def test_desktop_peer_negotiates_sdp_and_diagnostic_data_channel():
    async def scenario():
        from aiortc import RTCPeerConnection, RTCSessionDescription

        outbound = queue.Queue(maxsize=8)
        statuses = []
        desktop = DesktopWebRtcSession(
            outbound_signaling=outbound,
            ice_servers=[],
            on_status=statuses.append,
        )
        mobile = RTCPeerConnection()
        channel_open = asyncio.Event()
        pong_received = asyncio.Event()
        mobile_channel = None

        @mobile.on("datachannel")
        def on_datachannel(channel):
            nonlocal mobile_channel
            mobile_channel = channel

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
            assert offer["type"] == "offer"
            assert "a=candidate:" in offer["sdp"]
            await mobile.setRemoteDescription(
                RTCSessionDescription(sdp=offer["sdp"], type="offer")
            )
            answer = await mobile.createAnswer()
            await mobile.setLocalDescription(answer)
            assert mobile.localDescription is not None
            assert "a=candidate:" in mobile.localDescription.sdp
            desktop.handle_signaling({
                "message_type": "sdp.answer",
                "payload": {
                    "type": mobile.localDescription.type,
                    "sdp": mobile.localDescription.sdp,
                },
            })
            await asyncio.wait_for(channel_open.wait(), timeout=20)
            assert mobile_channel is not None
            mobile_channel.send(json.dumps({
                "type": "transport.ping",
                "nonce": "ci-smoke",
            }))
            await asyncio.wait_for(pong_received.wait(), timeout=10)
            assert "data_channel_open" in statuses
        finally:
            desktop.close()
            await mobile.close()

    asyncio.run(scenario())
