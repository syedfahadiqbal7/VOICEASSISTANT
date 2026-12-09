import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:web_socket_channel/io.dart';

import 'mobile_identity_service.dart';
import 'signaling_envelope.dart';

const Set<String> _remoteSignalingTypes = {
  'sdp.offer',
  'sdp.answer',
  'ice.candidate',
  'session.end',
};

/// Authenticated mobile endpoint for the existing desktop signaling relay.
///
/// This transports signed SDP/ICE control envelopes only. It deliberately does
/// not expose desktop commands or treat signaling authentication as command
/// authorization.
class RemoteSignalingService {
  RemoteSignalingService({
    required MobileIdentityService identity,
    this.onEnvelope,
    this.onError,
    this.onDisconnected,
  }) : _identity = identity;

  final MobileIdentityService _identity;
  final void Function(Map<String, dynamic> envelope)? onEnvelope;
  final void Function(Object error)? onError;
  final VoidCallback? onDisconnected;

  IOWebSocketChannel? _channel;
  StreamSubscription<dynamic>? _subscription;
  String _deviceId = '';
  String _desktopIdentityId = '';
  String _sessionId = '';
  String _desktopPublicKey = '';
  int _outgoingSequence = 0;
  int _incomingSequence = 0;
  Future<void> _incomingQueue = Future<void>.value();
  Future<void> _outgoingQueue = Future<void>.value();
  bool _closed = true;

  bool get isConnected => !_closed && _channel != null;

  Future<void> connect({
    required Uri desktopEndpoint,
    required String sessionId,
    required String accessTicket,
    required String deviceId,
    required String desktopIdentityId,
    required String desktopPublicKey,
  }) async {
    if (isConnected) {
      throw StateError('Remote signaling is already connected');
    }
    if (desktopEndpoint.scheme != 'https' ||
        desktopEndpoint.host.isEmpty ||
        desktopEndpoint.userInfo.isNotEmpty ||
        desktopEndpoint.hasQuery ||
        desktopEndpoint.hasFragment ||
        (desktopEndpoint.path.isNotEmpty && desktopEndpoint.path != '/') ||
        !_isId(sessionId) ||
        !_isId(deviceId) ||
        !_isId(desktopIdentityId) ||
        accessTicket.isEmpty ||
        accessTicket.length > 128 ||
        desktopPublicKey.length != 43) {
      throw const FormatException('A valid HTTPS endpoint and active remote identity are required');
    }

    _deviceId = deviceId;
    _desktopIdentityId = desktopIdentityId;
    _sessionId = sessionId;
    _desktopPublicKey = desktopPublicKey;
    _outgoingSequence = 0;
    _incomingSequence = 0;
    _incomingQueue = Future<void>.value();
    _outgoingQueue = Future<void>.value();
    _closed = false;

    final endpoint = desktopEndpoint.replace(
      scheme: 'wss',
      path: '/remote/signaling/mobile/$sessionId',
    );
    final channel = IOWebSocketChannel.connect(
      endpoint,
      headers: {
        'x-voiceassistant-device-id': deviceId,
        'x-voiceassistant-session-id': sessionId,
        'x-voiceassistant-session-ticket': accessTicket,
      },
      connectTimeout: const Duration(seconds: 5),
      pingInterval: const Duration(seconds: 20),
    );
    _channel = channel;
    try {
      await channel.ready.timeout(const Duration(seconds: 5));
    } catch (_) {
      await close();
      rethrow;
    }
    _subscription = channel.stream.listen(
      _handleFrame,
      onError: (Object error, StackTrace stack) {
        if (!_closed) onError?.call(error);
        unawaited(close(notify: true));
      },
      onDone: () => unawaited(close(notify: true)),
      cancelOnError: true,
    );
  }

  Future<void> send({
    required String messageType,
    required Map<String, dynamic> payload,
  }) {
    final operation = _outgoingQueue.then(
      (_) => _sendInOrder(messageType: messageType, payload: payload),
    );
    // A rejected send must not permanently poison the serialization queue.
    _outgoingQueue = operation.catchError((Object _) {});
    return operation;
  }

  Future<void> _sendInOrder({
    required String messageType,
    required Map<String, dynamic> payload,
  }) async {
    final channel = _channel;
    if (_closed || channel == null) {
      throw StateError('Remote signaling is not connected');
    }
    if (!_remoteSignalingTypes.contains(messageType)) {
      throw ArgumentError.value(messageType, 'messageType', 'Unsupported signaling type');
    }
    if (_outgoingSequence >= 9007199254740991) {
      throw StateError('Remote signaling sequence is exhausted');
    }
    final sequence = ++_outgoingSequence;
    final envelope = await SignalingEnvelopeService(identity: _identity).create(
      senderId: _deviceId,
      recipientId: _desktopIdentityId,
      sessionId: _sessionId,
      sequence: sequence,
      messageType: messageType,
      payload: payload,
    );
    if (_closed || !identical(channel, _channel)) {
      throw StateError('Remote signaling disconnected while signing the message');
    }
    channel.sink.add(jsonEncode(envelope));
  }

  void _handleFrame(dynamic raw) {
    // Preserve wire order while signature verification runs asynchronously.
    _incomingQueue = _incomingQueue.then((_) async {
      if (_closed) return;
      try {
        if (raw is! String || utf8.encode(raw).length > 64 * 1024) {
          throw const FormatException('Remote signaling frame is invalid or too large');
        }
        final decoded = jsonDecode(raw);
        if (decoded is! Map) {
          throw const FormatException('Remote signaling envelope must be an object');
        }
        final envelope = Map<String, dynamic>.from(decoded);
        final verified = await verifyDesktopEnvelope(
          envelope,
          expectedSenderId: _desktopIdentityId,
          expectedRecipientId: _deviceId,
          expectedSessionId: _sessionId,
          publicKey: _desktopPublicKey,
          previousSequence: _incomingSequence,
        );
        if (_closed) return;
        _incomingSequence = verified['sequence'] as int;
        onEnvelope?.call(verified);
        if (verified['message_type'] == 'session.end') {
          await close(notify: true);
        }
      } catch (error) {
        if (!_closed) onError?.call(error);
        await close(notify: true);
      }
    });
  }

  @visibleForTesting
  static Future<Map<String, dynamic>> verifyDesktopEnvelope(
    Map<String, dynamic> envelope, {
    required String expectedSenderId,
    required String expectedRecipientId,
    required String expectedSessionId,
    required String publicKey,
    required int previousSequence,
    int? nowMs,
  }) async {
    const fields = {
      'protocol_version', 'sender_id', 'recipient_id', 'session_id',
      'message_id', 'sequence', 'issued_at_ms', 'expires_at_ms',
      'message_type', 'payload', 'signature',
    };
    if (envelope.keys.toSet().difference(fields).isNotEmpty ||
        envelope.keys.toSet().length != fields.length ||
        envelope['protocol_version'] != signalingProtocolVersion ||
        envelope['sender_id'] != expectedSenderId ||
        envelope['recipient_id'] != expectedRecipientId ||
        envelope['session_id'] != expectedSessionId ||
        envelope['message_id'] is! String ||
        !_isId(envelope['message_id'] as String) ||
        envelope['sequence'] is! int ||
        (envelope['sequence'] as int) <= previousSequence ||
        envelope['issued_at_ms'] is! int ||
        envelope['expires_at_ms'] is! int ||
        envelope['payload'] is! Map ||
        envelope['message_type'] is! String ||
        !_remoteSignalingTypes.contains(envelope['message_type']) ||
        envelope['signature'] is! String) {
      throw const FormatException('Desktop signaling envelope metadata is invalid');
    }
    final now = nowMs ?? DateTime.now().toUtc().millisecondsSinceEpoch;
    final issued = envelope['issued_at_ms'] as int;
    final expires = envelope['expires_at_ms'] as int;
    if (issued < 0 ||
        issued > now + 10000 ||
        expires <= now ||
        expires <= issued ||
        expires - issued > 60000 ||
        issued < now - 70000) {
      throw const FormatException('Desktop signaling envelope is expired or has an invalid lifetime');
    }
    final signatureText = envelope['signature'] as String;
    if (signatureText.length != 86 ||
        !RegExp(r'^[A-Za-z0-9_-]+$').hasMatch(signatureText)) {
      throw const FormatException('Desktop signaling signature is malformed');
    }
    final signature = base64Url.decode(
      signatureText.padRight(signatureText.length + ((4 - signatureText.length % 4) % 4), '='),
    );
    if (signature.length != 64 ||
        base64Url.encode(signature).replaceAll('=', '') != signatureText) {
      throw const FormatException('Desktop signaling signature is not canonical');
    }
    final unsigned = Map<String, dynamic>.from(envelope)..remove('signature');
    if (!await MobileIdentityService.verify(
      publicKey: publicKey,
      message: canonicalSignalingBytes(unsigned),
      signature: signature,
    )) {
      throw const FormatException('Desktop signaling signature verification failed');
    }
    return Map<String, dynamic>.unmodifiable(envelope);
  }

  static bool _isId(String value) => RegExp(r'^[0-9a-f]{32}$').hasMatch(value);

  Future<void> close({bool notify = false}) async {
    if (_closed && _channel == null) return;
    _closed = true;
    final subscription = _subscription;
    _subscription = null;
    try {
      await subscription?.cancel();
    } catch (_) {}
    final channel = _channel;
    _channel = null;
    try {
      await channel?.sink.close();
    } catch (_) {}
    if (notify) onDisconnected?.call();
  }

  Future<void> dispose() => close();
}
