from __future__ import annotations

import asyncio
import json

import pytest
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from agent.remote_identity import RemoteIdentityStore
from mobile_api.desktop_webrtc import (
    DesktopWebRtcPeer,
    build_aiortc_configuration,
    parse_ice_candidate,
)
from mobile_api.remote_signaling import _LocalSignalingSocket
from mobile_api.signaling import ReplayGuard, verify_desktop_signaling_envelope


def test_desktop_ice_configuration_uses_device_bound_short_lived_turn_credentials():
    config = build_aiortc_configuration(
        "a" * 32,
        environ={
            "VOICEASSISTANT_STUN_URLS": "stun:stun.example.test:3478",
            "VOICEASSISTANT_TURN_URLS": "turns:turn.example.test:5349?transport=tcp",
            "VOICEASSISTANT_TURN_SHARED_SECRET": "s" * 40,
            "VOICEASSISTANT_TURN_CREDENTIAL_TTL_SECONDS": "300",
        },
        now_seconds=1_800_000_000,
    )
    assert len(config.iceServers) == 2
    turn = config.iceServers[1]
    assert turn.username == f"{1_800_000_300}:" + ("a" * 32)
    assert len(turn.credential) == 28
    assert "s" * 40 not in turn.credential


def test_desktop_ice_configuration_fails_closed_without_turn_secret():
    with pytest.raises(Exception, match="shared secret"):
        build_aiortc_configuration(
            "a" * 32,
            environ={
                "VOICEASSISTANT_TURN_URLS": "turn:turn.example.test:3478",
                "VOICEASSISTANT_TURN_SHARED_SECRET": "short",
            },
        )


def test_desktop_candidate_parser_accepts_valid_and_rejects_malformed_candidates():
    candidate = parse_ice_candidate({
        "candidate": "candidate:1 1 udp 2122260223 192.0.2.10 50000 typ host",
        "sdp_mid": "0",
        "sdp_m_line_index": 0,
    })
    assert candidate.foundation == "1"
    assert candidate.sdpMid == "0"
    assert candidate.sdpMLineIndex == 0

    with pytest.raises(ValueError):
        parse_ice_candidate({
            "candidate": "candidate:1 1 udp 1 192.0.2.10 50000 typ host",
            "sdp_mid": None,
            "sdp_m_line_index": -1,
        })
    with pytest.raises(ValueError):
        parse_ice_candidate({
            "candidate": "x" * 4097,
            "sdp_mid": None,
            "sdp_m_line_index": None,
        })

    with pytest.raises(ValueError, match="media section"):
        parse_ice_candidate({
            "candidate": "candidate:1 1 udp 2122260223 192.0.2.10 50000 typ host",
            "sdp_mid": None,
            "sdp_m_line_index": None,
        })

    with pytest.raises(ValueError, match="attributes"):
        parse_ice_candidate({
            "candidate": "candidate:1 2 udp 2122260223 192.0.2.10 50000 typ host",
            "sdp_mid": "0",
            "sdp_m_line_index": 0,
        })


def test_desktop_peer_answers_only_one_bounded_offer_and_signs_the_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "4d" * 32)
    identity = RemoteIdentityStore(tmp_path / "desktop_identity.json")
    metadata = identity.bootstrap(confirmed=True)

    class SessionStore:
        def authorize_desktop(self, **_kwargs):
            return True

    class Registry:
        pass

    class Signaling:
        def __init__(self):
            self.sent = []
        async def send_text(self, raw):
            self.sent.append(raw)
        async def close(self):
            pass

    class PeerConnection:
        def __init__(self):
            self.remoteDescription = None
            self.localDescription = None
            self.added = []
        async def setRemoteDescription(self, description):
            self.remoteDescription = description
        async def createAnswer(self):
            return RTCSessionDescription(sdp="v=0\\r\\n", type="answer")
        async def setLocalDescription(self, description):
            self.localDescription = description
        async def addIceCandidate(self, candidate):
            self.added.append(candidate)
        async def close(self):
            pass

    signaling = Signaling()
    peer = DesktopWebRtcPeer(
        session_id="b" * 32,
        device_id="a" * 32,
        signaling_peer=signaling,
        session_store=SessionStore(),
        device_registry=Registry(),
        identity_store=identity,
    )
    peer._peer_connection = PeerConnection()

    asyncio.run(peer._handle_offer({
        "type": "offer",
        "sdp": "v=0\\r\\n",
    }))
    assert len(signaling.sent) == 1
    envelope = json.loads(signaling.sent[0])
    verified = verify_desktop_signaling_envelope(
        envelope,
        identity_store=identity,
        expected_recipient_id="a" * 32,
        expected_session_id="b" * 32,
        replay_guard=ReplayGuard(),
    )
    assert verified["sender_id"] == metadata["identity_id"]
    assert verified["message_type"] == "sdp.answer"
    assert verified["payload"]["type"] == "answer"

    with pytest.raises(ValueError, match="Only one initial"):
        asyncio.run(peer._handle_offer({"type": "offer", "sdp": "v=0"}))


def test_desktop_peer_always_closes_signaling_when_authorization_fails():
    class SessionStore:
        def authorize_desktop(self, **_kwargs):
            return False

    class Signaling:
        def __init__(self):
            self.closed = False
        async def close(self):
            self.closed = True

    signaling = Signaling()
    peer = DesktopWebRtcPeer(
        session_id="b" * 32,
        device_id="a" * 32,
        signaling_peer=signaling,
        session_store=SessionStore(),
        device_registry=object(),
        identity_store=object(),
    )
    with pytest.raises(PermissionError):
        asyncio.run(peer.run())
    assert signaling.closed is True


def test_desktop_peer_always_closes_signaling_when_peer_creation_fails():
    class SessionStore:
        def authorize_desktop(self, **_kwargs):
            return True

    class Signaling:
        def __init__(self):
            self.closed = False
        async def close(self):
            self.closed = True

    signaling = Signaling()
    peer = DesktopWebRtcPeer(
        session_id="b" * 32,
        device_id="a" * 32,
        signaling_peer=signaling,
        session_store=SessionStore(),
        device_registry=object(),
        identity_store=object(),
    )
    def fail_peer_creation():
        raise RuntimeError("ICE configuration unavailable")
    peer._create_peer_connection = fail_peer_creation

    with pytest.raises(RuntimeError, match="ICE configuration"):
        asyncio.run(peer.run())
    assert signaling.closed is True


def test_local_desktop_signaling_adapter_keeps_both_directions_bounded():
    async def scenario():
        socket = _LocalSignalingSocket()
        await socket.accept()
        await socket.desktop_send_text('{"from":"desktop"}')
        assert await socket.receive_text() == '{"from":"desktop"}'
        await socket.send_text('{"from":"mobile"}')
        assert await socket.desktop_receive_text() == '{"from":"mobile"}'
        await socket.close()
        with pytest.raises(Exception):
            await socket.desktop_receive_text()

    asyncio.run(scenario())



def test_real_aiortc_datachannel_negotiation_stays_transport_only(tmp_path, monkeypatch):
    """Exercise a real local ICE/DTLS/SCTP exchange without enabling commands."""
    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "4d" * 32)
    identity = RemoteIdentityStore(tmp_path / "desktop_identity.json")
    identity.bootstrap(confirmed=True)

    class SessionStore:
        def authorize_desktop(self, **_kwargs):
            return True

    class Signaling:
        def __init__(self):
            self.sent = []
            self.closed = False

        async def send_text(self, raw):
            self.sent.append(raw)

        async def close(self):
            self.closed = True

    async def scenario():
        signaling = Signaling()
        desktop = DesktopWebRtcPeer(
            session_id="b" * 32,
            device_id="a" * 32,
            signaling_peer=signaling,
            session_store=SessionStore(),
            device_registry=object(),
            identity_store=identity,
        )
        desktop_pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        mobile_pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        desktop._peer_connection = desktop_pc
        desktop_pc.on("datachannel", desktop._on_data_channel)

        mobile_channel = mobile_pc.createDataChannel(
            "voiceassistant-control-v1", ordered=True,
        )
        channel_open = asyncio.Event()
        mobile_channel.on("open", channel_open.set)

        try:
            offer = await mobile_pc.createOffer()
            await mobile_pc.setLocalDescription(offer)
            await desktop._handle_offer({
                "type": "offer",
                "sdp": mobile_pc.localDescription.sdp,
            })

            assert len(signaling.sent) == 1
            answer_envelope = json.loads(signaling.sent[0])
            verified = verify_desktop_signaling_envelope(
                answer_envelope,
                identity_store=identity,
                expected_recipient_id="a" * 32,
                expected_session_id="b" * 32,
                replay_guard=ReplayGuard(),
            )
            assert verified["message_type"] == "sdp.answer"
            answer = verified["payload"]
            await mobile_pc.setRemoteDescription(
                RTCSessionDescription(sdp=answer["sdp"], type="answer"),
            )
            await asyncio.wait_for(channel_open.wait(), timeout=10)

            assert desktop._data_channel is not None
            assert desktop._data_channel.label == "voiceassistant-control-v1"
            assert desktop._data_channel.ordered is True

            # A command-shaped frame is deliberately ignored by the desktop
            # transport handler. It must not reach signaling or a command bridge.
            mobile_channel.send('{"type":"command","name":"open_application"}')
            await asyncio.sleep(0.1)
            assert len(signaling.sent) == 1
        finally:
            await mobile_pc.close()
            await desktop.close()

    asyncio.run(scenario())


from mobile_api.remote_channel_crypto import (
    RemoteChannelCryptoError,
    derive_remote_channel_keys,
    ephemeral_key_pair_from_private_bytes,
    generate_ephemeral_key_pair,
)


def test_remote_channel_x25519_hkdf_matches_cross_language_vector():
    mobile = ephemeral_key_pair_from_private_bytes(bytes(range(1, 33)))
    desktop = ephemeral_key_pair_from_private_bytes(bytes(range(33, 65)))
    kwargs = {
        "session_id": "b" * 32,
        "mobile_device_id": "a" * 32,
        "desktop_identity_id": "d" * 32,
    }
    mobile_keys = derive_remote_channel_keys(
        local_private_key=mobile.private_key,
        remote_public_key=desktop.public_key,
        **kwargs,
    )
    desktop_keys = derive_remote_channel_keys(
        local_private_key=desktop.private_key,
        remote_public_key=mobile.public_key,
        **kwargs,
    )
    assert mobile_keys == desktop_keys
    assert mobile_keys.mobile_to_desktop.hex() == (
        "48553fdf2b7419ccf0d7fb88ae781a7bef703d9b35dc1f9d683f9521d88c9c93"
    )
    assert mobile_keys.desktop_to_mobile.hex() == (
        "c85f7841d97c65e51af19ad3780f1bae5db4547c70d015c5610f2124025e32a0"
    )
    assert mobile_keys.mobile_to_desktop != mobile_keys.desktop_to_mobile


def test_remote_channel_crypto_rejects_invalid_public_key_and_context():
    pair = generate_ephemeral_key_pair()
    with pytest.raises(RemoteChannelCryptoError, match="public key"):
        derive_remote_channel_keys(
            local_private_key=pair.private_key,
            remote_public_key=b"short",
            session_id="b" * 32,
            mobile_device_id="a" * 32,
            desktop_identity_id="d" * 32,
        )
    with pytest.raises(RemoteChannelCryptoError, match="identifiers"):
        derive_remote_channel_keys(
            local_private_key=pair.private_key,
            remote_public_key=pair.public_key,
            session_id="not-a-session",
            mobile_device_id="a" * 32,
            desktop_identity_id="d" * 32,
        )


from mobile_api.remote_channel_frame import (
    RemoteChannelFrameCodec,
    RemoteChannelFrameError,
)


def test_remote_channel_aes_gcm_matches_dart_interoperability_vector():
    key = bytes(range(32))
    frame = RemoteChannelFrameCodec(key=key, direction=0).encode(b'{"type":"ping"}')
    assert frame.hex() == (
        "010000000000000000019d7959fc17ee4d72c44b7ca9760d17"
        "b69e4b7bf4a32c29038eff791d8bf873"
    )
    decoded = RemoteChannelFrameCodec(key=key, direction=0).decode(frame)
    assert (decoded.direction, decoded.sequence, decoded.plaintext) == (
        0, 1, b'{"type":"ping"}',
    )


def test_remote_channel_aes_gcm_replay_tamper_and_direction_guards():
    key = bytes(range(32))
    sender = RemoteChannelFrameCodec(key=key, direction=0)
    first, second = sender.encode(b"first"), sender.encode(b"second")
    receiver = RemoteChannelFrameCodec(key=key, direction=0)
    tampered = bytearray(first)
    tampered[-1] ^= 1
    with pytest.raises(RemoteChannelFrameError, match="authentication"):
        receiver.decode(bytes(tampered))
    assert receiver.decode(first).plaintext == b"first"
    assert receiver.decode(second).plaintext == b"second"
    with pytest.raises(RemoteChannelFrameError, match="replayed"):
        receiver.decode(first)
    with pytest.raises(RemoteChannelFrameError, match="direction"):
        RemoteChannelFrameCodec(key=key, direction=1).decode(first)


def test_remote_channel_aes_gcm_rejects_invalid_limits_and_truncation():
    with pytest.raises(RemoteChannelFrameError, match="key"):
        RemoteChannelFrameCodec(key=b"bad", direction=0)
    with pytest.raises(RemoteChannelFrameError, match="direction"):
        RemoteChannelFrameCodec(key=bytes(32), direction=2)
    with pytest.raises(RemoteChannelFrameError, match="truncated"):
        RemoteChannelFrameCodec(key=bytes(32), direction=0).decode(b"bad")
    limited = RemoteChannelFrameCodec(
        key=bytes(32), direction=0, max_plaintext_bytes=4,
    )
    with pytest.raises(RemoteChannelFrameError, match="non-empty"):
        limited.encode(b"")
    with pytest.raises(RemoteChannelFrameError, match="size limit"):
        limited.encode(b"12345")


def test_real_aiortc_datachannel_completes_signed_aead_finish_before_establishment(tmp_path, monkeypatch):
    """Exercise client_hello, server_hello and encrypted finish over real SCTP."""
    import base64
    import secrets
    import time

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from mobile_api.remote_channel_crypto import generate_ephemeral_key_pair, derive_remote_channel_keys
    from mobile_api.remote_channel_frame import RemoteChannelFrameCodec
    from mobile_api.signaling import canonical_json

    monkeypatch.setenv("VOICEASSISTANT_DATA_KEY", "4d" * 32)
    identity = RemoteIdentityStore(tmp_path / "desktop_identity.json")
    identity.bootstrap(confirmed=True)
    desktop_metadata = identity.status()
    mobile_signing_key = Ed25519PrivateKey.generate()
    mobile_public = mobile_signing_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    mobile_ephemeral = generate_ephemeral_key_pair()
    session_id = "b" * 32
    device_id = "a" * 32
    handshake_id = secrets.token_hex(16)
    issued_at_ms = int(time.time() * 1000)

    class SessionStore:
        active = True
        def authorize_desktop(self, **_kwargs):
            return self.active

    class Registry:
        def get_device_identity(self, requested_device_id):
            if requested_device_id != device_id:
                return None
            return {
                "device_id": device_id,
                "public_key": base64.urlsafe_b64encode(mobile_public).decode("ascii").rstrip("="),
            }

    class Signaling:
        def __init__(self):
            self.sent = []
        async def send_text(self, raw):
            self.sent.append(raw)
        async def close(self):
            return None

    unsigned = {
        "protocol_version": 1,
        "message_type": "client_hello",
        "session_id": session_id,
        "mobile_device_id": device_id,
        "desktop_identity_id": desktop_metadata["identity_id"],
        "handshake_id": handshake_id,
        "issued_at_ms": issued_at_ms,
        "mobile_ephemeral_public_key": base64.urlsafe_b64encode(
            mobile_ephemeral.public_key,
        ).decode("ascii").rstrip("="),
    }
    client_hello = {
        **unsigned,
        "signature": base64.urlsafe_b64encode(mobile_signing_key.sign(
            b"VOICEASSISTANT-REMOTE-CHANNEL-CLIENT-HELLO-v1\x00" + canonical_json(unsigned),
        )).decode("ascii").rstrip("="),
    }

    async def scenario():
        session_store = SessionStore()
        desktop = DesktopWebRtcPeer(
            session_id=session_id,
            device_id=device_id,
            signaling_peer=Signaling(),
            session_store=session_store,
            device_registry=Registry(),
            identity_store=identity,
        )
        desktop_pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        mobile_pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        desktop._peer_connection = desktop_pc
        desktop_pc.on("datachannel", desktop._on_data_channel)
        mobile_channel = mobile_pc.createDataChannel(
            "voiceassistant-control-v1", ordered=True,
        )
        channel_open = asyncio.Event()
        messages = asyncio.Queue()
        mobile_channel.on("open", channel_open.set)
        mobile_channel.on("message", messages.put_nowait)

        try:
            offer = await mobile_pc.createOffer()
            await mobile_pc.setLocalDescription(offer)
            await desktop._handle_offer({
                "type": "offer",
                "sdp": mobile_pc.localDescription.sdp,
            })
            answer = json.loads(desktop.signaling_peer.sent[0])
            verified = verify_desktop_signaling_envelope(
                answer,
                identity_store=identity,
                expected_recipient_id=device_id,
                expected_session_id=session_id,
                replay_guard=ReplayGuard(),
            )
            await mobile_pc.setRemoteDescription(RTCSessionDescription(
                sdp=verified["payload"]["sdp"], type="answer",
            ))
            await asyncio.wait_for(channel_open.wait(), timeout=10)
            mobile_channel.send(json.dumps(client_hello, sort_keys=True, separators=(",", ":")))

            server_hello_raw = await asyncio.wait_for(messages.get(), timeout=10)
            assert isinstance(server_hello_raw, str)
            server_hello = json.loads(server_hello_raw)
            server_unsigned = {key: value for key, value in server_hello.items() if key != "signature"}
            desktop_public = base64.urlsafe_b64decode(
                desktop_metadata["public_key"] + "=" * (-len(desktop_metadata["public_key"]) % 4),
            )
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            Ed25519PublicKey.from_public_bytes(desktop_public).verify(
                base64.urlsafe_b64decode(
                    server_hello["signature"] + "=" * (-len(server_hello["signature"]) % 4),
                ),
                b"VOICEASSISTANT-REMOTE-CHANNEL-SERVER-HELLO-v1\x00" + canonical_json(server_unsigned),
            )
            keys = derive_remote_channel_keys(
                local_private_key=mobile_ephemeral.private_key,
                remote_public_key=base64.urlsafe_b64decode(
                    server_hello["desktop_ephemeral_public_key"] + "=" * (
                        -len(server_hello["desktop_ephemeral_public_key"]) % 4
                    ),
                ),
                session_id=session_id,
                mobile_device_id=device_id,
                desktop_identity_id=desktop_metadata["identity_id"],
            )
            mobile_outbound = RemoteChannelFrameCodec(key=keys.mobile_to_desktop, direction=0)
            mobile_inbound = RemoteChannelFrameCodec(key=keys.desktop_to_mobile, direction=1)
            mobile_channel.send(mobile_outbound.encode(json.dumps({
                "type": "client_finish",
                "handshake_id": handshake_id,
            }, sort_keys=True, separators=(",", ":")).encode("utf-8")))

            server_finish_frame = await asyncio.wait_for(messages.get(), timeout=10)
            assert isinstance(server_finish_frame, bytes)
            finish = mobile_inbound.decode(server_finish_frame)
            assert json.loads(finish.plaintext) == {
                "type": "server_finish",
                "handshake_id": handshake_id,
            }
            assert desktop._channel_protocol_state == "awaiting_client_ack"
            mobile_channel.send(mobile_outbound.encode(json.dumps({
                "type": "client_ack",
                "handshake_id": handshake_id,
            }, sort_keys=True, separators=(",", ":")).encode("utf-8")))
            for _ in range(20):
                if desktop._channel_protocol_state == "established":
                    break
                await asyncio.sleep(0.01)
            assert desktop._channel_protocol_state == "established"

            # Authorization is rechecked for every authenticated application frame.
            session_store.active = False
            mobile_channel.send(mobile_outbound.encode(b'{"type":"command","name":"blocked"}'))
            await asyncio.sleep(0.1)
            assert desktop._channel_protocol_state == "failed"
        finally:
            await mobile_pc.close()
            await desktop.close()

    asyncio.run(scenario())



def test_desktop_datachannel_message_handlers_are_serialized_in_arrival_order():
    async def scenario():
        class Signaling:
            async def close(self):
                return None

        peer = DesktopWebRtcPeer(
            session_id="b" * 32,
            device_id="a" * 32,
            signaling_peer=Signaling(),
            session_store=object(),
            device_registry=object(),
            identity_store=object(),
        )
        channel = object()
        peer._data_channel = channel
        started = asyncio.Event()
        release_first = asyncio.Event()
        active = 0
        maximum_active = 0
        processed = []

        async def process(_channel, message):
            nonlocal active, maximum_active
            active += 1
            maximum_active = max(maximum_active, active)
            processed.append(message)
            if message == "first":
                started.set()
                await release_first.wait()
            active -= 1

        peer._process_channel_message = process
        first = asyncio.create_task(peer._handle_channel_message(channel, "first"))
        await asyncio.wait_for(started.wait(), timeout=1)
        second = asyncio.create_task(peer._handle_channel_message(channel, "second"))
        await asyncio.sleep(0)
        assert processed == ["first"]
        assert maximum_active == 1
        release_first.set()
        await asyncio.gather(first, second)
        assert processed == ["first", "second"]
        assert maximum_active == 1

    asyncio.run(scenario())



def test_desktop_datachannel_handshake_timeout_fails_closed(monkeypatch):
    import mobile_api.desktop_webrtc as desktop_webrtc_module

    monkeypatch.setattr(
        desktop_webrtc_module, "_CHANNEL_HANDSHAKE_TIMEOUT_SECONDS", 0.01,
    )

    class SessionStore:
        def authorize_desktop(self, **_kwargs):
            return True

    class Signaling:
        def __init__(self):
            self.closed = False
        async def close(self):
            self.closed = True

    class Channel:
        label = "voiceassistant-control-v1"
        ordered = True
        def __init__(self):
            self.closed = False
        def on(self, _event):
            return lambda callback: callback
        def close(self):
            self.closed = True

    async def scenario():
        signaling = Signaling()
        peer = DesktopWebRtcPeer(
            session_id="b" * 32,
            device_id="a" * 32,
            signaling_peer=signaling,
            session_store=SessionStore(),
            device_registry=object(),
            identity_store=object(),
        )
        channel = Channel()
        peer._on_data_channel(channel)
        await asyncio.sleep(0.05)
        assert peer._channel_protocol_state == "failed"
        assert peer._closed is True
        assert channel.closed is True
        assert signaling.closed is True

    asyncio.run(scenario())


def test_desktop_disconnected_connection_gets_bounded_recovery_grace(monkeypatch):
    import mobile_api.desktop_webrtc as desktop_webrtc_module

    original_sleep = asyncio.sleep

    async def quick_sleep(_seconds):
        await original_sleep(0)

    monkeypatch.setattr(desktop_webrtc_module.asyncio, "sleep", quick_sleep)

    class Signaling:
        def __init__(self):
            self.closed = False
        async def close(self):
            self.closed = True

    class PeerConnection:
        connectionState = "disconnected"

    async def scenario():
        signaling = Signaling()
        peer = DesktopWebRtcPeer(
            session_id="b" * 32,
            device_id="a" * 32,
            signaling_peer=signaling,
            session_store=object(),
            device_registry=object(),
            identity_store=object(),
        )
        peer._peer_connection = PeerConnection()
        peer._on_connection_state()
        recovery_task = peer._connection_recovery_task
        assert recovery_task is not None
        await recovery_task
        assert signaling.closed is True
        assert peer._closed is True

    asyncio.run(scenario())


def test_desktop_connection_recovery_cancels_disconnect_grace():
    class Signaling:
        def __init__(self):
            self.closed = False
        async def close(self):
            self.closed = True

    class PeerConnection:
        connectionState = "disconnected"

    async def scenario():
        signaling = Signaling()
        peer = DesktopWebRtcPeer(
            session_id="b" * 32,
            device_id="a" * 32,
            signaling_peer=signaling,
            session_store=object(),
            device_registry=object(),
            identity_store=object(),
        )
        connection = PeerConnection()
        peer._peer_connection = connection
        peer._on_connection_state()
        recovery_task = peer._connection_recovery_task
        connection.connectionState = "connected"
        peer._on_connection_state()
        assert peer._connection_recovery_task is None
        assert recovery_task.cancelled() or recovery_task.cancelling()
        assert signaling.closed is False
        await peer.close()

    asyncio.run(scenario())
