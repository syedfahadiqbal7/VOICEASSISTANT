import 'dart:typed_data';

import 'package:cryptography/cryptography.dart';

const int _protocolVersion = 1;
const int _headerLength = 10;
const int _tagLength = 16;
// Keep sequence values within the cross-platform JSON safe-integer range.
const int _maxSequence = 9007199254740991;
const int _defaultMaxPlaintextBytes = 64 * 1024;
const List<int> _noncePrefix = [0x56, 0x41, 0x31, 0x00];

class RemoteChannelFrameException implements Exception {
  const RemoteChannelFrameException(this.message);
  final String message;
  @override
  String toString() => message;
}

class DecodedRemoteChannelFrame {
  const DecodedRemoteChannelFrame({
    required this.direction,
    required this.sequence,
    required this.plaintext,
  });
  final int direction;
  final int sequence;
  final List<int> plaintext;
}

/// AES-256-GCM framing for one direction. Use the key derived for that
/// direction only, and instantiate only after the signed handshake succeeds.
class RemoteChannelFrameCodec {
  RemoteChannelFrameCodec({
    required List<int> key,
    required this.direction,
    this.maxPlaintextBytes = _defaultMaxPlaintextBytes,
  }) : _key = SecretKey(List<int>.unmodifiable(key)) {
    if (key.length != 32) {
      throw const RemoteChannelFrameException('AES-256-GCM key must be exactly 32 bytes');
    }
    if (direction != 0 && direction != 1) {
      throw const RemoteChannelFrameException('Frame direction is invalid');
    }
    if (maxPlaintextBytes < 1 || maxPlaintextBytes > _defaultMaxPlaintextBytes) {
      throw const RemoteChannelFrameException('Frame size limit is invalid');
    }
  }

  final SecretKey _key;
  final int direction;
  final int maxPlaintextBytes;
  final AesGcm _aead = AesGcm.with256bits();
  int _sendSequence = 0;
  int _highestReceivedSequence = 0;

  Future<List<int>> encode(List<int> plaintext) async {
    if (plaintext.isEmpty) {
      throw const RemoteChannelFrameException('Frame plaintext must be non-empty');
    }
    if (plaintext.length > maxPlaintextBytes) {
      throw const RemoteChannelFrameException('Frame plaintext exceeds its size limit');
    }
    if (_sendSequence >= _maxSequence) {
      throw const RemoteChannelFrameException('Frame sequence space is exhausted');
    }
    final sequence = _sendSequence + 1;
    final header = _header(sequence);
    final nonce = _nonce(sequence);
    final box = await _aead.encrypt(
      plaintext,
      secretKey: _key,
      nonce: nonce,
      aad: header,
    );
    _sendSequence = sequence;
    return List<int>.unmodifiable([...header, ...box.cipherText, ...box.mac.bytes]);
  }

  Future<DecodedRemoteChannelFrame> decode(List<int> frame) async {
    if (frame.length < _headerLength + _tagLength + 1) {
      throw const RemoteChannelFrameException('DataChannel frame is truncated');
    }
    if (frame.length > _headerLength + maxPlaintextBytes + _tagLength) {
      throw const RemoteChannelFrameException('DataChannel frame exceeds its size limit');
    }
    final bytes = Uint8List.fromList(frame);
    final data = ByteData.sublistView(bytes);
    final version = data.getUint8(0);
    final frameDirection = data.getUint8(1);
    final sequence = data.getUint64(2, Endian.big);
    if (version != _protocolVersion) {
      throw const RemoteChannelFrameException('DataChannel protocol version is unsupported');
    }
    if (frameDirection != direction) {
      throw const RemoteChannelFrameException('DataChannel frame direction is invalid');
    }
    if (sequence == 0 || sequence <= _highestReceivedSequence) {
      throw const RemoteChannelFrameException('DataChannel frame is replayed or out of order');
    }
    final header = bytes.sublist(0, _headerLength);
    final cipherText = bytes.sublist(_headerLength, bytes.length - _tagLength);
    final mac = Mac(bytes.sublist(bytes.length - _tagLength));
    List<int> plaintext;
    try {
      plaintext = await _aead.decrypt(
        SecretBox(cipherText, nonce: _nonce(sequence), mac: mac),
        secretKey: _key,
        aad: header,
      );
    } on SecretBoxAuthenticationError {
      throw const RemoteChannelFrameException('DataChannel frame authentication failed');
    }
    if (plaintext.isEmpty || plaintext.length > maxPlaintextBytes) {
      throw const RemoteChannelFrameException('DataChannel plaintext is invalid');
    }
    // Replay state changes only after successful authentication.
    _highestReceivedSequence = sequence;
    return DecodedRemoteChannelFrame(
      direction: frameDirection,
      sequence: sequence,
      plaintext: List<int>.unmodifiable(plaintext),
    );
  }

  List<int> _header(int sequence) {
    final bytes = ByteData(_headerLength);
    bytes.setUint8(0, _protocolVersion);
    bytes.setUint8(1, direction);
    bytes.setUint64(2, sequence, Endian.big);
    return bytes.buffer.asUint8List();
  }

  List<int> _nonce(int sequence) {
    final bytes = ByteData(12);
    for (var i = 0; i < _noncePrefix.length; i++) {
      bytes.setUint8(i, _noncePrefix[i]);
    }
    bytes.setUint64(4, sequence, Endian.big);
    return bytes.buffer.asUint8List();
  }
}
