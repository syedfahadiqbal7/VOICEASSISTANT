from __future__ import annotations

import pytest

from mobile_api.remote_channel_frame import (
    RemoteChannelFrameCodec,
    RemoteChannelFrameError,
)


def test_aes_gcm_frame_matches_dart_interoperability_vector():
    key = bytes(range(32))
    encoder = RemoteChannelFrameCodec(key=key, direction=0)
    frame = encoder.encode(b'{"type":"ping"}')
    assert frame.hex() == (
        "010000000000000000019d7959fc17ee4d72c44b7ca9760d17"
        "b69e4b7bf4a32c29038eff791d8bf873"
    )
    decoder = RemoteChannelFrameCodec(key=key, direction=0)
    decoded = decoder.decode(frame)
    assert decoded.direction == 0
    assert decoded.sequence == 1
    assert decoded.plaintext == b'{"type":"ping"}'


def test_aes_gcm_frame_rejects_tampering_without_advancing_replay_state():
    key = bytes(range(32))
    encoder = RemoteChannelFrameCodec(key=key, direction=0)
    first = encoder.encode(b"first")
    second = encoder.encode(b"second")
    receiver = RemoteChannelFrameCodec(key=key, direction=0)
    tampered = bytearray(first)
    tampered[-1] ^= 1
    with pytest.raises(RemoteChannelFrameError, match="authentication"):
        receiver.decode(bytes(tampered))
    assert receiver.decode(first).plaintext == b"first"
    assert receiver.decode(second).plaintext == b"second"


def test_aes_gcm_frame_rejects_replay_wrong_direction_and_malformed_frames():
    key = bytes(range(32))
    sender = RemoteChannelFrameCodec(key=key, direction=0)
    frame = sender.encode(b"hello")
    receiver = RemoteChannelFrameCodec(key=key, direction=0)
    receiver.decode(frame)
    with pytest.raises(RemoteChannelFrameError, match="replayed"):
        receiver.decode(frame)
    with pytest.raises(RemoteChannelFrameError, match="direction"):
        RemoteChannelFrameCodec(key=key, direction=1).decode(frame)
    with pytest.raises(RemoteChannelFrameError, match="truncated"):
        receiver.decode(b"short")


def test_aes_gcm_frame_enforces_key_direction_and_payload_limits():
    with pytest.raises(RemoteChannelFrameError, match="key"):
        RemoteChannelFrameCodec(key=b"short", direction=0)
    with pytest.raises(RemoteChannelFrameError, match="direction"):
        RemoteChannelFrameCodec(key=bytes(32), direction=2)
    codec = RemoteChannelFrameCodec(
        key=bytes(32), direction=0, max_plaintext_bytes=4,
    )
    with pytest.raises(RemoteChannelFrameError, match="non-empty"):
        codec.encode(b"")
    with pytest.raises(RemoteChannelFrameError, match="size limit"):
        codec.encode(b"12345")
