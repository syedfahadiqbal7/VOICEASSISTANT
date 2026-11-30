import 'dart:async';
import 'dart:collection';
import 'dart:convert';

import 'package:cryptography/cryptography.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:web_socket_channel/io.dart';
import 'package:web_socket_channel/web_socket_channel.dart';

import 'mobile_identity_service.dart';
import 'signaling_envelope.dart';

const String _relayAudience = 'voiceassistant-relay';
const int _maxRelayFrameBytes = 64 * 1024;

class MobileRelayException implements Exception {
  const MobileRelayException(this.message);
  final String message;
  @override
  String toString() => message;
}

/// Authenticated mobile-to-relay signaling socket. It does not establish
/// WebRTC, authorize commands, or replace the existing direct desktop socket.
class MobileRelayConnection {
  MobileRelayConnection._(
    this._channel, {
    required this.desktopId,
    required this.mobileId,
    required this.sessionId,
    required this.desktopPublicKey,
    required this.iceServers,
  });

  final WebSocketChannel _channel;
  final String desktopId;
  final String mobileId;
  final String sessionId;
  final String desktopPublicKey;
  final List<Map<String, dynamic>> iceServers;
  final SignalingEnvelopeService _signaling = SignalingEnvelopeService();
  final SignalingReplayGuard _replayGuard = SignalingReplayGuard();
  int _outboundSequence = 0;

  static const Set<String> _allowedSignalingTypes = {
    'sdp.offer', 'sdp.answer', 'ice.candidate', 'ice.complete',
  };

  /// Send only an end-to-end signed SDP/ICE envelope over the authenticated
  /// relay. This method does not send or authorize remote-control commands.
  Future<Map<String, dynamic>> sendSignaling({
    required String messageType,
    required Map<String, dynamic> payload,
    int ttlMs = 30000,
  }) async {
    if (_closed) throw const MobileRelayException('Relay connection is closed');
    if (!_allowedSignalingTypes.contains(messageType)) {
      throw const MobileRelayException('Unsupported relay signaling message type');
    }
    final envelope = await _signaling.create(
      senderId: mobileId,
      recipientId: desktopId,
      sessionId: sessionId,
      sequence: ++_outboundSequence,
      messageType: messageType,
      payload: payload,
      ttlMs: ttlMs,
    );
    final wire = jsonEncode(envelope);
    if (utf8.encode(wire).length > _maxRelayFrameBytes) {
      throw const MobileRelayException('Relay signaling frame exceeds its byte limit');
    }
    _channel.sink.add(wire);
    return envelope;
  }

  Future<void> _acceptIncomingFrame(Map<String, dynamic> frame) async {
    if (!_allowedSignalingTypes.contains(frame['message_type'])) {
      throw const MobileRelayException('Relay frame is not an allowed signaling envelope');
    }
    final verified = await _signaling.verify(
      envelope: frame,
      publicKey: desktopPublicKey,
      expectedSenderId: desktopId,
      expectedRecipientId: mobileId,
      expectedSessionId: sessionId,
      replayGuard: _replayGuard,
    );
    if (_frames.isClosed) return;
    if (_frames.hasListener) {
      _frames.add(verified);
    } else {
      if (_pendingFrames.length >= 16) {
        throw const MobileRelayException('Too many signaling frames arrived before a consumer was ready');
      }
      _pendingFrames.addLast(verified);
    }
  }

  final Queue<Map<String, dynamic>> _pendingFrames =
      ListQueue<Map<String, dynamic>>();

  /// Drain a bounded pre-subscription buffer after a consumer attaches.
  List<Map<String, dynamic>> takePendingFrames() {
    final pending = List<Map<String, dynamic>>.from(_pendingFrames);
    _pendingFrames.clear();
    return pending;
  }

  final StreamController<Map<String, dynamic>> _frames =
      StreamController<Map<String, dynamic>>.broadcast();

  Stream<Map<String, dynamic>> get frames => _frames.stream;
  bool _closed = false;
  StreamSubscription<dynamic>? _subscription;

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    await _subscription?.cancel();
    await _channel.sink.close();
    if (!_frames.isClosed) await _frames.close();
  }

  static const FlutterSecureStorage _storage = FlutterSecureStorage();
  static MobileRelayConnection? active;

  static Future<void> disconnect() async {
    final current = active;
    active = null;
    await current?.close();
  }

  /// Strict structural validation, also used by unit tests before any network
  /// operation is attempted.
  static Map<String, dynamic> parsePayload(String raw) {
    if (utf8.encode(raw).length > 16 * 1024) {
      throw const MobileRelayException('Relay QR exceeds its size limit');
    }
    dynamic value;
    try {
      value = jsonDecode(raw);
    } catch (_) {
      throw const MobileRelayException('Relay QR is not valid JSON');
    }
    const fields = {
      'type', 'version', 'relay_url', 'grant', 'grant_signature',
      'ice_servers', 'ice_config_signature',
      'desktop_identity', 'mobile_identity',
    };
    if (value is! Map<String, dynamic> ||
        value.keys.toSet().difference(fields).isNotEmpty ||
        value.keys.toSet().length != fields.length ||
        value['type'] != 'voiceassistant_relay_session' ||
        value['version'] != 1) {
      throw const MobileRelayException('Unsupported relay QR format');
    }
    final uri = Uri.tryParse(value['relay_url'] is String ? value['relay_url'] as String : '');
    final relayPort = uri == null ? -1 : (uri.hasPort ? uri.port : 443);
    if (uri == null ||
        uri.scheme != 'wss' ||
        uri.host.isEmpty ||
        uri.userInfo.isNotEmpty ||
        uri.hasQuery ||
        uri.hasFragment ||
        (uri.path.isNotEmpty && uri.path != '/') ||
        relayPort != 443 && relayPort != 8443) {
      throw const MobileRelayException('Relay endpoint must be a trusted WSS origin');
    }
    final grant = value['grant'];
    const grantFields = {
      'protocol_version', 'audience', 'relay_url', 'session_id', 'desktop_id', 'mobile_id',
      'desktop_public_key', 'mobile_public_key', 'issued_at_ms', 'expires_at_ms',
      'session_expires_at_ms',
    };
    if (grant is! Map<String, dynamic> ||
        grant.keys.toSet().difference(grantFields).isNotEmpty ||
        grant.keys.toSet().length != grantFields.length ||
        grant['protocol_version'] != 1 ||
        grant['audience'] != _relayAudience ||
        grant['relay_url'] != value['relay_url'] ||
        !_id(grant['session_id']) ||
        !_id(grant['desktop_id']) ||
        !_id(grant['mobile_id']) ||
        grant['issued_at_ms'] is! int ||
        grant['expires_at_ms'] is! int) {
      throw const MobileRelayException('Relay grant fields are invalid');
    }
    final now = DateTime.now().millisecondsSinceEpoch;
    final issued = grant['issued_at_ms'] as int;
    final expires = grant['expires_at_ms'] as int;
    final sessionExpires = grant['session_expires_at_ms'] as int;
    if (issued > now + 30000 || expires <= now ||
        expires <= issued || expires - issued > 900000 ||
        sessionExpires <= expires ||
        sessionExpires - issued > 8 * 60 * 60 * 1000 ||
        sessionExpires <= now) {
      throw const MobileRelayException('Relay grant or active session lifetime is invalid or expired');
    }
    final signature = value['grant_signature'];
    final iceConfigSignature = value['ice_config_signature'];
    final iceServers = value['ice_servers'];
    if (signature is! String ||
        signature.length != 86 ||
        !RegExp(r'^[A-Za-z0-9_-]{86}
    final desktop = value['desktop_identity'];
    final mobile = value['mobile_identity'];
    if (desktop is! Map<String, dynamic> ||
        mobile is! Map<String, dynamic> ||
        desktop.keys.toSet().difference({
          'identity_id', 'algorithm', 'public_key', 'fingerprint_sha256',
        }).isNotEmpty ||
        desktop.keys.toSet().length != 4 ||
        mobile.keys.toSet().difference({
          'device_id', 'algorithm', 'fingerprint_sha256',
        }).isNotEmpty ||
        mobile.keys.toSet().length != 3 ||
        desktop['identity_id'] != grant['desktop_id'] ||
        desktop['algorithm'] != 'Ed25519' ||
        desktop['public_key'] != grant['desktop_public_key'] ||
        desktop['fingerprint_sha256'] is! String ||
        mobile['device_id'] != grant['mobile_id'] ||
        mobile['algorithm'] != 'Ed25519' ||
        mobile['fingerprint_sha256'] is! String) {
      throw const MobileRelayException('Relay identity metadata does not match the grant');
    }
    return value;
  }

  static bool _id(dynamic value) =>
      value is String && RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  static String _fingerprint(List<int> bytes) {
    return bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join();
  }

  static List<int> _decodeKey(dynamic value, String label) {
    if (value is! String || value.length != 43 ||
        !RegExp(r'^[A-Za-z0-9_-]{43}$').hasMatch(value)) {
      throw MobileRelayException('$label public key is malformed');
    }
    try {
      final bytes = base64Url.decode('$value=');
      if (bytes.length != 32 ||
          base64Url.encode(bytes).replaceAll('=', '') != value) {
        throw const FormatException();
      }
      return bytes;
    } catch (_) {
      throw MobileRelayException('$label public key is not canonical Ed25519 base64url');
    }
  }

  static List<int> _decodeSignature(String value) {
    try {
      final bytes = base64Url.decode('$value==');
      if (bytes.length != 64 ||
          base64Url.encode(bytes).replaceAll('=', '') != value) {
        throw const FormatException();
      }
      return bytes;
    } catch (_) {
      throw const MobileRelayException('Relay grant signature is invalid');
    }
  }

  static Future<MobileRelayConnection> connectFromQr(String raw) async {
    final payload = parsePayload(raw);
    final grant = Map<String, dynamic>.from(payload['grant'] as Map);
    final desktop = Map<String, dynamic>.from(payload['desktop_identity'] as Map);
    final mobile = Map<String, dynamic>.from(payload['mobile_identity'] as Map);
    final desktopKey = _decodeKey(grant['desktop_public_key'], 'Desktop');
    final mobileKey = _decodeKey(grant['mobile_public_key'], 'Mobile');
    final desktopFingerprint = _fingerprint((await Sha256().hash(desktopKey)).bytes);
    final mobileFingerprint = _fingerprint((await Sha256().hash(mobileKey)).bytes);
    if (desktop['public_key'] != grant['desktop_public_key'] ||
        desktop['fingerprint_sha256'] != desktopFingerprint ||
        mobile['fingerprint_sha256'] != mobileFingerprint) {
      throw const MobileRelayException('Relay identity fingerprint does not match its key');
    }

    final signature = _decodeSignature(payload['grant_signature'] as String);
    if (!await MobileIdentityService.verify(
      publicKey: grant['desktop_public_key'] as String,
      message: canonicalSignalingBytes(grant),
      signature: signature,
    )) {
      throw const MobileRelayException('Desktop relay grant signature is invalid');
    }
    final iceServers = List<Map<String, dynamic>>.from(
      (payload['ice_servers'] as List).map(
        (entry) => Map<String, dynamic>.from(entry as Map),
      ),
    );
    final iceConfig = <String, dynamic>{
      'protocol_version': 1,
      'session_id': grant['session_id'],
      'mobile_id': grant['mobile_id'],
      'session_expires_at_ms': grant['session_expires_at_ms'],
      'ice_servers': iceServers,
    };
    final iceConfigSignature = _decodeSignature(
      payload['ice_config_signature'] as String,
    );
    if (!await MobileIdentityService.verify(
      publicKey: grant['desktop_public_key'] as String,
      message: canonicalSignalingBytes(iceConfig),
      signature: iceConfigSignature,
    )) {
      throw const MobileRelayException('Desktop ICE configuration signature is invalid');
    }

    final identity = await MobileIdentityService().load();
    if (identity == null ||
        identity.publicKey != grant['mobile_public_key'] ||
        identity.fingerprintSha256 != mobileFingerprint) {
      throw const MobileRelayException(
        'This phone identity does not match the enrolled mobile key in this QR',
      );
    }
    final savedDeviceId = await _storage.read(key: 'mobile_device_id');
    if (savedDeviceId == null || savedDeviceId != grant['mobile_id']) {
      throw const MobileRelayException('This relay QR belongs to a different paired phone');
    }

    final pinnedId = await _storage.read(key: 'desktop_identity_id');
    if (pinnedId == desktop['identity_id']) {
      final pinnedKey = await _storage.read(key: 'desktop_identity_public_key');
      final pinnedFingerprint = await _storage.read(key: 'desktop_identity_fingerprint');
      if (pinnedKey != desktop['public_key'] ||
          pinnedFingerprint != desktopFingerprint) {
        throw const MobileRelayException('Pinned desktop identity changed; relay connection blocked');
      }
    }

    final relayUrl = Uri.parse(payload['relay_url'] as String);
    final socketUri = relayUrl.replace(
      path: '/v1/relay/${grant['session_id']}/mobile',
    );
    final channel = IOWebSocketChannel.connect(
      socketUri,
      connectTimeout: const Duration(seconds: 10),
    );
    final connection = MobileRelayConnection._(
      channel,
      desktopId: grant['desktop_id'] as String,
      mobileId: grant['mobile_id'] as String,
      sessionId: grant['session_id'] as String,
      desktopPublicKey: grant['desktop_public_key'] as String,
      iceServers: List<Map<String, dynamic>>.unmodifiable(iceServers),
    );
    final ready = Completer<void>();
    var authSent = false;
    final subscription = channel.stream.listen((dynamic raw) async {
      try {
        if (raw is! String) {
          throw const MobileRelayException('Relay frame must be text');
        }
        final frameBytes = utf8.encode(raw).length;
        if (frameBytes > _maxRelayFrameBytes) {
          throw const MobileRelayException('Relay frame exceeds its byte limit');
        }
        if (!ready.isCompleted && frameBytes > 4096) {
          throw const MobileRelayException('Relay handshake frame exceeds its size limit');
        }
        final frame = jsonDecode(raw);
        if (frame is! Map<String, dynamic>) {
          throw const MobileRelayException('Relay handshake frame is malformed');
        }
        if (ready.isCompleted) {
          await connection._acceptIncomingFrame(frame);
          return;
        }
        if (!authSent) {
          if (frame.keys.toSet().difference({'type', 'challenge', 'protocol_version'}).isNotEmpty ||
              frame.length != 3 ||
              frame['type'] != 'relay.challenge' ||
              frame['protocol_version'] != 1 ||
              frame['challenge'] is! String ||
              !RegExp(r'^[0-9a-f]{64}$').hasMatch(frame['challenge'] as String)) {
            throw const MobileRelayException('Relay challenge does not match protocol v1');
          }
          final issuedAt = DateTime.now().millisecondsSinceEpoch;
          final proof = {
            'protocol_version': 1,
            'session_id': grant['session_id'],
            'side': 'mobile',
            'challenge': frame['challenge'],
            'grant_sha256': _fingerprint((await Sha256().hash(canonicalSignalingBytes(grant))).bytes),
            'issued_at_ms': issuedAt,
          };
          final proofSignature = base64Url.encode(
            await MobileIdentityService().sign(canonicalSignalingBytes(proof)),
          ).replaceAll('=', '');
          channel.sink.add(jsonEncode({
            'type': 'relay.authenticate',
            'grant': grant,
            'grant_signature': payload['grant_signature'],
            'issued_at_ms': issuedAt,
            'proof_signature': proofSignature,
          }));
          authSent = true;
          return;
        }
        if (frame['type'] == 'relay.peer_ready') {
          if (frame['protocol_version'] != 1 || frame.length != 2) {
            throw const MobileRelayException('Relay peer-ready frame is malformed');
          }
          if (!ready.isCompleted) ready.complete();
          return;
        }
        if (frame['type'] == 'relay.error') {
          throw MobileRelayException(frame['message']?.toString() ?? 'Relay rejected the session');
        }
        throw const MobileRelayException('Unexpected frame received before relay peer authentication');
      } catch (error, stack) {
        if (!ready.isCompleted) {
          ready.completeError(error, stack);
        } else if (!connection._frames.isClosed) {
          connection._frames.addError(error, stack);
        }
      }
    }, onError: (Object error, StackTrace stack) {
      if (!ready.isCompleted) {
        ready.completeError(error, stack);
      } else if (!connection._frames.isClosed) {
        connection._frames.addError(error, stack);
      }
    }, onDone: () {
      if (!ready.isCompleted) {
        ready.completeError(const MobileRelayException('Relay closed before peer authentication'));
      } else if (!connection._frames.isClosed) {
        connection._frames.close();
      }
    });

    connection._subscription = subscription;
    try {
      await ready.future.timeout(const Duration(seconds: 125));
      await _storage.write(key: 'desktop_identity_id', value: desktop['identity_id'] as String);
      await _storage.write(key: 'desktop_identity_public_key', value: desktop['public_key'] as String);
      await _storage.write(key: 'desktop_identity_fingerprint', value: desktopFingerprint);
      // The authenticated socket remains open for the next signed signaling stage.
      await disconnect();
      active = connection;
      return connection;
    } catch (_) {
      await subscription.cancel();
      await channel.sink.close();
      rethrow;
    }
  }
}
).hasMatch(signature) ||
        iceConfigSignature is! String ||
        iceConfigSignature.length != 86 ||
        !RegExp(r'^[A-Za-z0-9_-]{86}
    final desktop = value['desktop_identity'];
    final mobile = value['mobile_identity'];
    if (desktop is! Map<String, dynamic> ||
        mobile is! Map<String, dynamic> ||
        desktop.keys.toSet().difference({
          'identity_id', 'algorithm', 'public_key', 'fingerprint_sha256',
        }).isNotEmpty ||
        desktop.keys.toSet().length != 4 ||
        mobile.keys.toSet().difference({
          'device_id', 'algorithm', 'fingerprint_sha256',
        }).isNotEmpty ||
        mobile.keys.toSet().length != 3 ||
        desktop['identity_id'] != grant['desktop_id'] ||
        desktop['algorithm'] != 'Ed25519' ||
        desktop['public_key'] != grant['desktop_public_key'] ||
        desktop['fingerprint_sha256'] is! String ||
        mobile['device_id'] != grant['mobile_id'] ||
        mobile['algorithm'] != 'Ed25519' ||
        mobile['fingerprint_sha256'] is! String) {
      throw const MobileRelayException('Relay identity metadata does not match the grant');
    }
    return value;
  }

  static bool _id(dynamic value) =>
      value is String && RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  static String _fingerprint(List<int> bytes) {
    return bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join();
  }

  static List<int> _decodeKey(dynamic value, String label) {
    if (value is! String || value.length != 43 ||
        !RegExp(r'^[A-Za-z0-9_-]{43}$').hasMatch(value)) {
      throw MobileRelayException('$label public key is malformed');
    }
    try {
      final bytes = base64Url.decode('$value=');
      if (bytes.length != 32 ||
          base64Url.encode(bytes).replaceAll('=', '') != value) {
        throw const FormatException();
      }
      return bytes;
    } catch (_) {
      throw MobileRelayException('$label public key is not canonical Ed25519 base64url');
    }
  }

  static List<int> _decodeSignature(String value) {
    try {
      final bytes = base64Url.decode('$value==');
      if (bytes.length != 64 ||
          base64Url.encode(bytes).replaceAll('=', '') != value) {
        throw const FormatException();
      }
      return bytes;
    } catch (_) {
      throw const MobileRelayException('Relay grant signature is invalid');
    }
  }

  static Future<MobileRelayConnection> connectFromQr(String raw) async {
    final payload = parsePayload(raw);
    final grant = Map<String, dynamic>.from(payload['grant'] as Map);
    final desktop = Map<String, dynamic>.from(payload['desktop_identity'] as Map);
    final mobile = Map<String, dynamic>.from(payload['mobile_identity'] as Map);
    final desktopKey = _decodeKey(grant['desktop_public_key'], 'Desktop');
    final mobileKey = _decodeKey(grant['mobile_public_key'], 'Mobile');
    final desktopFingerprint = _fingerprint((await Sha256().hash(desktopKey)).bytes);
    final mobileFingerprint = _fingerprint((await Sha256().hash(mobileKey)).bytes);
    if (desktop['public_key'] != grant['desktop_public_key'] ||
        desktop['fingerprint_sha256'] != desktopFingerprint ||
        mobile['fingerprint_sha256'] != mobileFingerprint) {
      throw const MobileRelayException('Relay identity fingerprint does not match its key');
    }

    final signature = _decodeSignature(payload['grant_signature'] as String);
    if (!await MobileIdentityService.verify(
      publicKey: grant['desktop_public_key'] as String,
      message: canonicalSignalingBytes(grant),
      signature: signature,
    )) {
      throw const MobileRelayException('Desktop relay grant signature is invalid');
    }

    final identity = await MobileIdentityService().load();
    if (identity == null ||
        identity.publicKey != grant['mobile_public_key'] ||
        identity.fingerprintSha256 != mobileFingerprint) {
      throw const MobileRelayException(
        'This phone identity does not match the enrolled mobile key in this QR',
      );
    }
    final savedDeviceId = await _storage.read(key: 'mobile_device_id');
    if (savedDeviceId == null || savedDeviceId != grant['mobile_id']) {
      throw const MobileRelayException('This relay QR belongs to a different paired phone');
    }

    final pinnedId = await _storage.read(key: 'desktop_identity_id');
    if (pinnedId == desktop['identity_id']) {
      final pinnedKey = await _storage.read(key: 'desktop_identity_public_key');
      final pinnedFingerprint = await _storage.read(key: 'desktop_identity_fingerprint');
      if (pinnedKey != desktop['public_key'] ||
          pinnedFingerprint != desktopFingerprint) {
        throw const MobileRelayException('Pinned desktop identity changed; relay connection blocked');
      }
    }

    final relayUrl = Uri.parse(payload['relay_url'] as String);
    final socketUri = relayUrl.replace(
      path: '/v1/relay/${grant['session_id']}/mobile',
    );
    final channel = IOWebSocketChannel.connect(
      socketUri,
      connectTimeout: const Duration(seconds: 10),
    );
    final connection = MobileRelayConnection._(
      channel,
      desktopId: grant['desktop_id'] as String,
      mobileId: grant['mobile_id'] as String,
      sessionId: grant['session_id'] as String,
      desktopPublicKey: grant['desktop_public_key'] as String,
    );
    final ready = Completer<void>();
    var authSent = false;
    final subscription = channel.stream.listen((dynamic raw) async {
      try {
        if (raw is! String) {
          throw const MobileRelayException('Relay frame must be text');
        }
        final frameBytes = utf8.encode(raw).length;
        if (frameBytes > _maxRelayFrameBytes) {
          throw const MobileRelayException('Relay frame exceeds its byte limit');
        }
        if (!ready.isCompleted && frameBytes > 4096) {
          throw const MobileRelayException('Relay handshake frame exceeds its size limit');
        }
        final frame = jsonDecode(raw);
        if (frame is! Map<String, dynamic>) {
          throw const MobileRelayException('Relay handshake frame is malformed');
        }
        if (ready.isCompleted) {
          await connection._acceptIncomingFrame(frame);
          return;
        }
        if (!authSent) {
          if (frame.keys.toSet().difference({'type', 'challenge', 'protocol_version'}).isNotEmpty ||
              frame.length != 3 ||
              frame['type'] != 'relay.challenge' ||
              frame['protocol_version'] != 1 ||
              frame['challenge'] is! String ||
              !RegExp(r'^[0-9a-f]{64}$').hasMatch(frame['challenge'] as String)) {
            throw const MobileRelayException('Relay challenge does not match protocol v1');
          }
          final issuedAt = DateTime.now().millisecondsSinceEpoch;
          final proof = {
            'protocol_version': 1,
            'session_id': grant['session_id'],
            'side': 'mobile',
            'challenge': frame['challenge'],
            'grant_sha256': _fingerprint((await Sha256().hash(canonicalSignalingBytes(grant))).bytes),
            'issued_at_ms': issuedAt,
          };
          final proofSignature = base64Url.encode(
            await MobileIdentityService().sign(canonicalSignalingBytes(proof)),
          ).replaceAll('=', '');
          channel.sink.add(jsonEncode({
            'type': 'relay.authenticate',
            'grant': grant,
            'grant_signature': payload['grant_signature'],
            'issued_at_ms': issuedAt,
            'proof_signature': proofSignature,
          }));
          authSent = true;
          return;
        }
        if (frame['type'] == 'relay.peer_ready') {
          if (frame['protocol_version'] != 1 || frame.length != 2) {
            throw const MobileRelayException('Relay peer-ready frame is malformed');
          }
          if (!ready.isCompleted) ready.complete();
          return;
        }
        if (frame['type'] == 'relay.error') {
          throw MobileRelayException(frame['message']?.toString() ?? 'Relay rejected the session');
        }
        throw const MobileRelayException('Unexpected frame received before relay peer authentication');
      } catch (error, stack) {
        if (!ready.isCompleted) {
          ready.completeError(error, stack);
        } else if (!connection._frames.isClosed) {
          connection._frames.addError(error, stack);
        }
      }
    }, onError: (Object error, StackTrace stack) {
      if (!ready.isCompleted) {
        ready.completeError(error, stack);
      } else if (!connection._frames.isClosed) {
        connection._frames.addError(error, stack);
      }
    }, onDone: () {
      if (!ready.isCompleted) {
        ready.completeError(const MobileRelayException('Relay closed before peer authentication'));
      } else if (!connection._frames.isClosed) {
        connection._frames.close();
      }
    });

    connection._subscription = subscription;
    try {
      await ready.future.timeout(const Duration(seconds: 125));
      await _storage.write(key: 'desktop_identity_id', value: desktop['identity_id'] as String);
      await _storage.write(key: 'desktop_identity_public_key', value: desktop['public_key'] as String);
      await _storage.write(key: 'desktop_identity_fingerprint', value: desktopFingerprint);
      // The authenticated socket remains open for the next signed signaling stage.
      await disconnect();
      active = connection;
      return connection;
    } catch (_) {
      await subscription.cancel();
      await channel.sink.close();
      rethrow;
    }
  }
}
).hasMatch(iceConfigSignature) ||
        iceServers is! List ||
        iceServers.length > 8 ||
        iceServers.any((entry) => entry is! Map<String, dynamic>)) {
      throw const MobileRelayException('Relay grant or ICE configuration signature is malformed');
    }
    final desktop = value['desktop_identity'];
    final mobile = value['mobile_identity'];
    if (desktop is! Map<String, dynamic> ||
        mobile is! Map<String, dynamic> ||
        desktop.keys.toSet().difference({
          'identity_id', 'algorithm', 'public_key', 'fingerprint_sha256',
        }).isNotEmpty ||
        desktop.keys.toSet().length != 4 ||
        mobile.keys.toSet().difference({
          'device_id', 'algorithm', 'fingerprint_sha256',
        }).isNotEmpty ||
        mobile.keys.toSet().length != 3 ||
        desktop['identity_id'] != grant['desktop_id'] ||
        desktop['algorithm'] != 'Ed25519' ||
        desktop['public_key'] != grant['desktop_public_key'] ||
        desktop['fingerprint_sha256'] is! String ||
        mobile['device_id'] != grant['mobile_id'] ||
        mobile['algorithm'] != 'Ed25519' ||
        mobile['fingerprint_sha256'] is! String) {
      throw const MobileRelayException('Relay identity metadata does not match the grant');
    }
    return value;
  }

  static bool _id(dynamic value) =>
      value is String && RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  static String _fingerprint(List<int> bytes) {
    return bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join();
  }

  static List<int> _decodeKey(dynamic value, String label) {
    if (value is! String || value.length != 43 ||
        !RegExp(r'^[A-Za-z0-9_-]{43}$').hasMatch(value)) {
      throw MobileRelayException('$label public key is malformed');
    }
    try {
      final bytes = base64Url.decode('$value=');
      if (bytes.length != 32 ||
          base64Url.encode(bytes).replaceAll('=', '') != value) {
        throw const FormatException();
      }
      return bytes;
    } catch (_) {
      throw MobileRelayException('$label public key is not canonical Ed25519 base64url');
    }
  }

  static List<int> _decodeSignature(String value) {
    try {
      final bytes = base64Url.decode('$value==');
      if (bytes.length != 64 ||
          base64Url.encode(bytes).replaceAll('=', '') != value) {
        throw const FormatException();
      }
      return bytes;
    } catch (_) {
      throw const MobileRelayException('Relay grant signature is invalid');
    }
  }

  static Future<MobileRelayConnection> connectFromQr(String raw) async {
    final payload = parsePayload(raw);
    final grant = Map<String, dynamic>.from(payload['grant'] as Map);
    final desktop = Map<String, dynamic>.from(payload['desktop_identity'] as Map);
    final mobile = Map<String, dynamic>.from(payload['mobile_identity'] as Map);
    final desktopKey = _decodeKey(grant['desktop_public_key'], 'Desktop');
    final mobileKey = _decodeKey(grant['mobile_public_key'], 'Mobile');
    final desktopFingerprint = _fingerprint((await Sha256().hash(desktopKey)).bytes);
    final mobileFingerprint = _fingerprint((await Sha256().hash(mobileKey)).bytes);
    if (desktop['public_key'] != grant['desktop_public_key'] ||
        desktop['fingerprint_sha256'] != desktopFingerprint ||
        mobile['fingerprint_sha256'] != mobileFingerprint) {
      throw const MobileRelayException('Relay identity fingerprint does not match its key');
    }

    final signature = _decodeSignature(payload['grant_signature'] as String);
    if (!await MobileIdentityService.verify(
      publicKey: grant['desktop_public_key'] as String,
      message: canonicalSignalingBytes(grant),
      signature: signature,
    )) {
      throw const MobileRelayException('Desktop relay grant signature is invalid');
    }

    final identity = await MobileIdentityService().load();
    if (identity == null ||
        identity.publicKey != grant['mobile_public_key'] ||
        identity.fingerprintSha256 != mobileFingerprint) {
      throw const MobileRelayException(
        'This phone identity does not match the enrolled mobile key in this QR',
      );
    }
    final savedDeviceId = await _storage.read(key: 'mobile_device_id');
    if (savedDeviceId == null || savedDeviceId != grant['mobile_id']) {
      throw const MobileRelayException('This relay QR belongs to a different paired phone');
    }

    final pinnedId = await _storage.read(key: 'desktop_identity_id');
    if (pinnedId == desktop['identity_id']) {
      final pinnedKey = await _storage.read(key: 'desktop_identity_public_key');
      final pinnedFingerprint = await _storage.read(key: 'desktop_identity_fingerprint');
      if (pinnedKey != desktop['public_key'] ||
          pinnedFingerprint != desktopFingerprint) {
        throw const MobileRelayException('Pinned desktop identity changed; relay connection blocked');
      }
    }

    final relayUrl = Uri.parse(payload['relay_url'] as String);
    final socketUri = relayUrl.replace(
      path: '/v1/relay/${grant['session_id']}/mobile',
    );
    final channel = IOWebSocketChannel.connect(
      socketUri,
      connectTimeout: const Duration(seconds: 10),
    );
    final connection = MobileRelayConnection._(
      channel,
      desktopId: grant['desktop_id'] as String,
      mobileId: grant['mobile_id'] as String,
      sessionId: grant['session_id'] as String,
      desktopPublicKey: grant['desktop_public_key'] as String,
    );
    final ready = Completer<void>();
    var authSent = false;
    final subscription = channel.stream.listen((dynamic raw) async {
      try {
        if (raw is! String) {
          throw const MobileRelayException('Relay frame must be text');
        }
        final frameBytes = utf8.encode(raw).length;
        if (frameBytes > _maxRelayFrameBytes) {
          throw const MobileRelayException('Relay frame exceeds its byte limit');
        }
        if (!ready.isCompleted && frameBytes > 4096) {
          throw const MobileRelayException('Relay handshake frame exceeds its size limit');
        }
        final frame = jsonDecode(raw);
        if (frame is! Map<String, dynamic>) {
          throw const MobileRelayException('Relay handshake frame is malformed');
        }
        if (ready.isCompleted) {
          await connection._acceptIncomingFrame(frame);
          return;
        }
        if (!authSent) {
          if (frame.keys.toSet().difference({'type', 'challenge', 'protocol_version'}).isNotEmpty ||
              frame.length != 3 ||
              frame['type'] != 'relay.challenge' ||
              frame['protocol_version'] != 1 ||
              frame['challenge'] is! String ||
              !RegExp(r'^[0-9a-f]{64}$').hasMatch(frame['challenge'] as String)) {
            throw const MobileRelayException('Relay challenge does not match protocol v1');
          }
          final issuedAt = DateTime.now().millisecondsSinceEpoch;
          final proof = {
            'protocol_version': 1,
            'session_id': grant['session_id'],
            'side': 'mobile',
            'challenge': frame['challenge'],
            'grant_sha256': _fingerprint((await Sha256().hash(canonicalSignalingBytes(grant))).bytes),
            'issued_at_ms': issuedAt,
          };
          final proofSignature = base64Url.encode(
            await MobileIdentityService().sign(canonicalSignalingBytes(proof)),
          ).replaceAll('=', '');
          channel.sink.add(jsonEncode({
            'type': 'relay.authenticate',
            'grant': grant,
            'grant_signature': payload['grant_signature'],
            'issued_at_ms': issuedAt,
            'proof_signature': proofSignature,
          }));
          authSent = true;
          return;
        }
        if (frame['type'] == 'relay.peer_ready') {
          if (frame['protocol_version'] != 1 || frame.length != 2) {
            throw const MobileRelayException('Relay peer-ready frame is malformed');
          }
          if (!ready.isCompleted) ready.complete();
          return;
        }
        if (frame['type'] == 'relay.error') {
          throw MobileRelayException(frame['message']?.toString() ?? 'Relay rejected the session');
        }
        throw const MobileRelayException('Unexpected frame received before relay peer authentication');
      } catch (error, stack) {
        if (!ready.isCompleted) {
          ready.completeError(error, stack);
        } else if (!connection._frames.isClosed) {
          connection._frames.addError(error, stack);
        }
      }
    }, onError: (Object error, StackTrace stack) {
      if (!ready.isCompleted) {
        ready.completeError(error, stack);
      } else if (!connection._frames.isClosed) {
        connection._frames.addError(error, stack);
      }
    }, onDone: () {
      if (!ready.isCompleted) {
        ready.completeError(const MobileRelayException('Relay closed before peer authentication'));
      } else if (!connection._frames.isClosed) {
        connection._frames.close();
      }
    });

    connection._subscription = subscription;
    try {
      await ready.future.timeout(const Duration(seconds: 125));
      await _storage.write(key: 'desktop_identity_id', value: desktop['identity_id'] as String);
      await _storage.write(key: 'desktop_identity_public_key', value: desktop['public_key'] as String);
      await _storage.write(key: 'desktop_identity_fingerprint', value: desktopFingerprint);
      // The authenticated socket remains open for the next signed signaling stage.
      await disconnect();
      active = connection;
      return connection;
    } catch (_) {
      await subscription.cancel();
      await channel.sink.close();
      rethrow;
    }
  }
}
