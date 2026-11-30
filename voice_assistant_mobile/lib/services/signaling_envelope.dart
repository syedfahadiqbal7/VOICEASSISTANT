import 'dart:convert';
import 'dart:math' as math;

import 'mobile_identity_service.dart';

const int signalingProtocolVersion = 1;
const int _maxEnvelopeBytes = 64 * 1024;
const int _maxSignalingTtlMs = 60000;
const int _maxSafeInteger = 9007199254740991;

class SignalingEnvelopeException implements Exception {
  const SignalingEnvelopeException(this.message);

  final String message;

  @override
  String toString() => message;
}

/// Canonical JSON used for Ed25519 signaling signatures.
///
/// Object keys are sorted recursively; UTF-8 is emitted without ASCII
/// escaping. Protocol payloads deliberately reject floating point numbers so
/// Python and Dart cannot disagree about their serialized representation.
List<int> canonicalSignalingBytes(Map<String, dynamic> value) {
  dynamic normalize(dynamic item, [int depth = 0]) {
    if (depth > 12) {
      throw const SignalingEnvelopeException('Payload nesting exceeds its limit');
    }
    if (item == null || item is bool) return item;
    if (item is String) {
      if (utf8.encode(item).length > 16384) {
        throw const SignalingEnvelopeException('Payload string exceeds its limit');
      }
      return item;
    }
    if (item is int) {
      if (item.abs() > _maxSafeInteger) {
        throw const SignalingEnvelopeException('Payload integer exceeds safe range');
      }
      return item;
    }
    if (item is double) {
      throw const SignalingEnvelopeException('Floating-point payload values are not supported');
    }
    if (item is List) {
      if (item.length > 256) {
        throw const SignalingEnvelopeException('Payload array exceeds its limit');
      }
      return item.map((value) => normalize(value, depth + 1)).toList();
    }
    if (item is Map) {
      if (item.length > 256 || item.keys.any((key) =>
          key is! String || key.length > 128 ||
          key.codeUnits.any((unit) => unit > 0x7f))) {
        throw const SignalingEnvelopeException('Payload object is invalid or too large');
      }
      final keys = item.keys.cast<String>().toList()..sort();
      return <String, dynamic>{
        for (final key in keys) key: normalize(item[key], depth + 1),
      };
    }
    throw const SignalingEnvelopeException('Payload contains a non-JSON value');
  }

  final normalized = normalize(value);
  final bytes = utf8.encode(jsonEncode(normalized));
  if (bytes.length > _maxEnvelopeBytes) {
    throw const SignalingEnvelopeException('Canonical signaling data exceeds its size limit');
  }
  return bytes;
}

class SignalingEnvelopeService {
  SignalingEnvelopeService({MobileIdentityService? identity})
      : _identity = identity ?? MobileIdentityService();

  final MobileIdentityService _identity;

  Future<Map<String, dynamic>> create({
    required String senderId,
    required String recipientId,
    required String sessionId,
    required int sequence,
    required String messageType,
    required Map<String, dynamic> payload,
    int? nowMs,
    int ttlMs = 30000,
  }) async {
    final now = nowMs ?? DateTime.now().toUtc().millisecondsSinceEpoch;
    if (!_isId(senderId) || !_isId(recipientId) || !_isId(sessionId) ||
        sequence < 1 || sequence > _maxSafeInteger ||
        now < 0 || now + ttlMs > _maxSafeInteger ||
        !RegExp(r'^[a-z][a-z0-9_.-]{0,63}$').hasMatch(messageType) ||
        ttlMs < 1000 || ttlMs > _maxSignalingTtlMs) {
      throw const SignalingEnvelopeException('Invalid signaling envelope metadata');
    }

    final unsigned = <String, dynamic>{
      'protocol_version': signalingProtocolVersion,
      'sender_id': senderId,
      'recipient_id': recipientId,
      'session_id': sessionId,
      'message_id': _newMessageId(),
      'sequence': sequence,
      'issued_at_ms': now,
      'expires_at_ms': now + ttlMs,
      'message_type': messageType,
      'payload': payload,
    };
    final bytes = canonicalSignalingBytes(unsigned);
    final signature = await _identity.sign(bytes);
    final signed = <String, dynamic>{
      ...unsigned,
      'signature': base64Url.encode(signature).replaceAll('=', ''),
    };
    canonicalSignalingBytes(signed);
    return signed;
  }


  /// Verify a peer envelope against the already-pinned peer key.
  ///
  /// Callers must resolve [publicKey] from the enrolled desktop/mobile
  /// identity store, never from the untrusted envelope itself.
  Future<Map<String, dynamic>> verify({
    required Map<String, dynamic> envelope,
    required String publicKey,
    required String expectedSenderId,
    required String expectedRecipientId,
    required String expectedSessionId,
    required SignalingReplayGuard replayGuard,
    int? nowMs,
  }) async {
    const fields = {
      'protocol_version',
      'sender_id',
      'recipient_id',
      'session_id',
      'message_id',
      'sequence',
      'issued_at_ms',
      'expires_at_ms',
      'message_type',
      'payload',
      'signature',
    };
    if (envelope.keys.toSet().difference(fields).isNotEmpty ||
        envelope.keys.toSet().length != fields.length ||
        envelope['protocol_version'] != signalingProtocolVersion ||
        envelope['sender_id'] != expectedSenderId ||
        envelope['recipient_id'] != expectedRecipientId ||
        envelope['session_id'] != expectedSessionId ||
        !_isId(expectedSenderId) ||
        !_isId(expectedRecipientId) ||
        !_isId(expectedSessionId) ||
        envelope['message_id'] is! String ||
        !RegExp(r'^[0-9a-f]{32} => RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  static String _newMessageId() {
    // 128 bits from the platform CSPRNG; UUID formatting is normalized to hex.
    final random = List<int>.generate(16, (_) => _secureRandomByte());
    random[6] = (random[6] & 0x0f) | 0x40;
    random[8] = (random[8] & 0x3f) | 0x80;
    return random.map((byte) => byte.toRadixString(16).padLeft(2, '0')).join();
  }

  static final math.Random _random = math.Random.secure();
  static int _secureRandomByte() => _random.nextInt(256);
}
).hasMatch(envelope['message_id'] as String) ||
        envelope['sequence'] is! int ||
        (envelope['sequence'] as int) < 1 ||
        (envelope['sequence'] as int) > _maxSafeInteger ||
        envelope['issued_at_ms'] is! int ||
        envelope['expires_at_ms'] is! int ||
        envelope['message_type'] is! String ||
        !RegExp(r'^[a-z][a-z0-9_.-]{0,63} => RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  static String _newMessageId() {
    // 128 bits from the platform CSPRNG; UUID formatting is normalized to hex.
    final random = List<int>.generate(16, (_) => _secureRandomByte());
    random[6] = (random[6] & 0x0f) | 0x40;
    random[8] = (random[8] & 0x3f) | 0x80;
    return random.map((byte) => byte.toRadixString(16).padLeft(2, '0')).join();
  }

  static final math.Random _random = math.Random.secure();
  static int _secureRandomByte() => _random.nextInt(256);
}
).hasMatch(envelope['message_type'] as String) ||
        envelope['payload'] is! Map<String, dynamic> ||
        envelope['signature'] is! String) {
      throw const SignalingEnvelopeException('Signaling envelope fields are invalid');
    }

    final now = nowMs ?? DateTime.now().toUtc().millisecondsSinceEpoch;
    final issued = envelope['issued_at_ms'] as int;
    final expires = envelope['expires_at_ms'] as int;
    if (issued < 0 || expires < 0 ||
        issued > now + 10000 ||
        expires <= now ||
        expires <= issued ||
        expires - issued > _maxSignalingTtlMs ||
        issued < now - _maxSignalingTtlMs - 10000) {
      throw const SignalingEnvelopeException('Signaling envelope is expired or has an invalid lifetime');
    }

    final encodedSignature = envelope['signature'] as String;
    if (!RegExp(r'^[A-Za-z0-9_-]{86} => RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  static String _newMessageId() {
    // 128 bits from the platform CSPRNG; UUID formatting is normalized to hex.
    final random = List<int>.generate(16, (_) => _secureRandomByte());
    random[6] = (random[6] & 0x0f) | 0x40;
    random[8] = (random[8] & 0x3f) | 0x80;
    return random.map((byte) => byte.toRadixString(16).padLeft(2, '0')).join();
  }

  static final math.Random _random = math.Random.secure();
  static int _secureRandomByte() => _random.nextInt(256);
}
).hasMatch(encodedSignature)) {
      throw const SignalingEnvelopeException('Signaling signature is malformed');
    }
    List<int> signature;
    try {
      signature = base64Url.decode('$encodedSignature==');
      if (signature.length != 64 ||
          base64Url.encode(signature).replaceAll('=', '') != encodedSignature) {
        throw const FormatException();
      }
    } catch (_) {
      throw const SignalingEnvelopeException('Signaling signature is not canonical Ed25519 base64url');
    }

    final unsigned = Map<String, dynamic>.from(envelope)..remove('signature');
    if (!await MobileIdentityService.verify(
      publicKey: publicKey,
      message: canonicalSignalingBytes(unsigned),
      signature: signature,
    )) {
      throw const SignalingEnvelopeException('Signaling envelope signature verification failed');
    }

    replayGuard.accept(
      sessionId: expectedSessionId,
      senderId: expectedSenderId,
      sequence: envelope['sequence'] as int,
      messageId: envelope['message_id'] as String,
      expiresAtMs: expires,
      nowMs: now,
    );
    return unsigned;
  }

  static bool _isId(String value) => RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  static String _newMessageId() {
    // 128 bits from the platform CSPRNG; UUID formatting is normalized to hex.
    final random = List<int>.generate(16, (_) => _secureRandomByte());
    random[6] = (random[6] & 0x0f) | 0x40;
    random[8] = (random[8] & 0x3f) | 0x80;
    return random.map((byte) => byte.toRadixString(16).padLeft(2, '0')).join();
  }

  static final math.Random _random = math.Random.secure();
  static int _secureRandomByte() => _random.nextInt(256);
}


/// Bounded, in-memory replay protection. Create one guard per live session.
class SignalingReplayGuard {
  SignalingReplayGuard({this.maxEntries = 20000}) {
    if (maxEntries < 1 || maxEntries > 20000) {
      throw ArgumentError.value(maxEntries, 'maxEntries', 'Must be between 1 and 20000');
    }
  }

  final int maxEntries;
  final Map<String, int> _highestSequence = {};
  final Map<String, int> _sequenceExpiry = {};
  final Map<String, int> _messageExpiry = {};
  final Map<String, int> _senderExpiry = {};

  void accept({
    required String sessionId,
    required String senderId,
    required int sequence,
    required String messageId,
    required int expiresAtMs,
    required int nowMs,
  }) {
    _sequenceExpiry.removeWhere((key, expiry) => expiry <= nowMs);
    _messageExpiry.removeWhere((key, expiry) => expiry <= nowMs);
    _senderExpiry.removeWhere((key, expiry) {
      if (expiry > nowMs) return false;
      _highestSequence.remove(key);
      return true;
    });
    final senderKey = '$sessionId:$senderId';
    final sequenceKey = '$senderKey:$sequence';
    final messageKey = '$senderKey:$messageId';
    final highest = _highestSequence[senderKey];
    if ((highest != null && sequence <= highest) ||
        _sequenceExpiry.containsKey(sequenceKey) ||
        _messageExpiry.containsKey(messageKey)) {
      throw const SignalingEnvelopeException('Replayed or out-of-order signaling sequence');
    }
    if (_sequenceExpiry.length >= maxEntries ||
        _messageExpiry.length >= maxEntries ||
        (highest == null && _highestSequence.length >= maxEntries)) {
      throw const SignalingEnvelopeException('Signaling replay-protection capacity reached');
    }
    _highestSequence[senderKey] = sequence;
    _senderExpiry[senderKey] = expiresAtMs;
    _sequenceExpiry[sequenceKey] = expiresAtMs;
    _messageExpiry[messageKey] = expiresAtMs;
  }
}
