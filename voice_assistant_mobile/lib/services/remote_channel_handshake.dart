import 'dart:convert';
import 'dart:math';

import 'package:cryptography/cryptography.dart';

import 'mobile_identity_service.dart';
import 'remote_channel_crypto.dart';

const List<int> _clientDomain = [
  86, 79, 73, 67, 69, 65, 83, 83, 73, 83, 84, 65, 78, 84, 45, 82,
  69, 77, 79, 84, 69, 45, 67, 72, 65, 78, 78, 69, 76, 45, 67, 76,
  73, 69, 78, 84, 45, 72, 69, 76, 76, 79, 45, 118, 49, 0,
];
const List<int> _serverDomain = [
  86, 79, 73, 67, 69, 65, 83, 83, 73, 83, 84, 65, 78, 84, 45, 82,
  69, 77, 79, 84, 69, 45, 67, 72, 65, 78, 78, 69, 76, 45, 83, 69,
  82, 86, 69, 82, 45, 72, 69, 76, 76, 79, 45, 118, 49, 0,
];
final RegExp _handshakeIdPattern = RegExp(r'^[0-9a-f]{32}$');
const int _handshakeTtlMs = 60000;
const int _clockSkewMs = 10000;

String _canonicalHandshakeJson(Map<String, dynamic> value) {
  final keys = value.keys.toList()..sort();
  return jsonEncode({for (final key in keys) key: value[key]});
}

String _encodeHandshakeBytes(List<int> bytes) =>
    base64Url.encode(bytes).replaceAll('=', '');

List<int> _decodeHandshakeBytes(dynamic value, int length) {
  if (value is! String ||
      value.isEmpty ||
      value.length > 128 ||
      value.contains('=') ||
      !RegExp(r'^[A-Za-z0-9_-]+$').hasMatch(value)) {
    throw const FormatException('Handshake base64url field is malformed');
  }
  try {
    final decoded = base64Url.decode(
      value.padRight(value.length + ((4 - value.length % 4) % 4), '='),
    );
    if (decoded.length != length || _encodeHandshakeBytes(decoded) != value) {
      throw const FormatException('Handshake base64url field has invalid length or encoding');
    }
    return decoded;
  } catch (_) {
    throw const FormatException('Handshake base64url field is malformed');
  }
}

String _randomHandshakeId() {
  final random = Random.secure();
  return List<int>.generate(16, (_) => random.nextInt(256))
      .map((byte) => byte.toRadixString(16).padLeft(2, '0'))
      .join();
}

/// Mobile initiator for the signed X25519 handshake.
///
/// The server must validate the client signature against the paired device
/// registry. The client validates the server signature against the QR-pinned
/// desktop Ed25519 key. No AEAD keys are returned before that verification.
class MobileRemoteChannelHandshake {
  MobileRemoteChannelHandshake({
    required this.identity,
    required this.sessionId,
    required this.mobileDeviceId,
    required this.desktopIdentityId,
    required this.desktopPublicKey,
    int? nowMs,
    String? handshakeId,
  }) : _nowMs = nowMs ?? DateTime.now().toUtc().millisecondsSinceEpoch,
       _handshakeId = handshakeId ?? _randomHandshakeId();

  final MobileIdentityService identity;
  final String sessionId;
  final String mobileDeviceId;
  final String desktopIdentityId;
  final String desktopPublicKey;
  final int _nowMs;
  final String _handshakeId;

  RemoteChannelEphemeralKeyPair? _ephemeral;
  Map<String, dynamic>? _clientHello;
  String? _clientSignature;
  bool _completed = false;

  Future<Map<String, dynamic>> createClientHello() async {
    if (_clientHello != null || _completed) {
      throw StateError('Client handshake hello has already been created');
    }
    for (final value in [sessionId, mobileDeviceId, desktopIdentityId]) {
      if (!_handshakeIdPattern.hasMatch(value)) {
        throw const FormatException('Handshake context identifiers are invalid');
      }
    }
    if (!_handshakeIdPattern.hasMatch(_handshakeId)) {
      throw const FormatException('Handshake identifier is invalid');
    }
    _ephemeral = await RemoteChannelCrypto.generateEphemeralKeyPair();
    final unsigned = <String, dynamic>{
      'protocol_version': remoteChannelProtocolVersion,
      'message_type': 'client_hello',
      'session_id': sessionId,
      'mobile_device_id': mobileDeviceId,
      'desktop_identity_id': desktopIdentityId,
      'handshake_id': _handshakeId,
      'issued_at_ms': _nowMs,
      'mobile_ephemeral_public_key': _encodeHandshakeBytes(_ephemeral!.publicKey),
    };
    final signature = await identity.sign([
      ..._clientDomain,
      ...utf8.encode(_canonicalHandshakeJson(unsigned)),
    ]);
    _clientSignature = _encodeHandshakeBytes(signature);
    _clientHello = Map<String, dynamic>.unmodifiable({
      ...unsigned,
      'signature': _clientSignature,
    });
    return _clientHello!;
  }

  Future<RemoteChannelKeys> acceptServerHello(Map<String, dynamic> message) async {
    if (_completed || _clientHello == null || _ephemeral == null || _clientSignature == null) {
      throw StateError('Client handshake has not started or is already complete');
    }
    const expectedFields = {
      'protocol_version', 'message_type', 'session_id', 'mobile_device_id',
      'desktop_identity_id', 'handshake_id', 'issued_at_ms',
      'mobile_ephemeral_public_key', 'desktop_ephemeral_public_key',
      'mobile_signature', 'signature',
    };
    if (message.keys.toSet().difference(expectedFields).isNotEmpty ||
        message.keys.toSet().length != expectedFields.length) {
      throw const FormatException('Server handshake message has an invalid shape');
    }
    if (message['protocol_version'] != remoteChannelProtocolVersion ||
        message['message_type'] != 'server_hello' ||
        message['session_id'] != sessionId ||
        message['mobile_device_id'] != mobileDeviceId ||
        message['desktop_identity_id'] != desktopIdentityId ||
        message['handshake_id'] != _handshakeId ||
        message['issued_at_ms'] != _nowMs ||
        message['mobile_ephemeral_public_key'] !=
            _clientHello!['mobile_ephemeral_public_key'] ||
        message['mobile_signature'] != _clientSignature) {
      throw const FormatException('Server handshake context or transcript does not match');
    }
    final now = DateTime.now().toUtc().millisecondsSinceEpoch;
    if (_nowMs > now + _clockSkewMs ||
        _nowMs < now - _handshakeTtlMs - _clockSkewMs) {
      throw const FormatException('Server handshake is expired or issued in the future');
    }
    final desktopEphemeral = _decodeHandshakeBytes(
      message['desktop_ephemeral_public_key'],
      32,
    );
    final signature = _decodeHandshakeBytes(message['signature'], 64);
    final unsigned = Map<String, dynamic>.from(message)..remove('signature');
    final verified = await MobileIdentityService.verify(
      publicKey: desktopPublicKey,
      message: [
        ..._serverDomain,
        ...utf8.encode(_canonicalHandshakeJson(unsigned)),
      ],
      signature: signature,
    );
    if (!verified) {
      throw const FormatException('Desktop handshake signature verification failed');
    }
    final keys = await RemoteChannelCrypto.derive(
      localKeyPair: _ephemeral!.keyPair,
      remotePublicKey: desktopEphemeral,
      sessionId: sessionId,
      mobileDeviceId: mobileDeviceId,
      desktopIdentityId: desktopIdentityId,
    );
    _completed = true;
    _ephemeral = null;
    return keys;
  }
}
