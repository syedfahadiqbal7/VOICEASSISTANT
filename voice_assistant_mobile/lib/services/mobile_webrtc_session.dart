import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:flutter_webrtc/flutter_webrtc.dart';

import 'mobile_relay_client.dart';

const String _transportChannelLabel = 'voiceassistant.transport.v1';
const int _maxSdpBytes = 16 * 1024;
const int _maxDataChannelMessageBytes = 4096;

/// Negotiates a WebRTC connection over an already authenticated relay.
///
/// The only DataChannel messages handled here are transport.ping / pong.
/// Remote commands, screen capture, microphone and camera access are not
/// implemented by this session.
class MobileWebRtcSession {
  MobileWebRtcSession({
    required this.relay,
    this.onStatus,
  });

  final MobileRelayConnection relay;
  final void Function(String status)? onStatus;

  static MobileWebRtcSession? active;

  static Future<void> disconnectActive() async {
    final current = active;
    active = null;
    await current?.close();
    await MobileRelayConnection.disconnect();
  }

  RTCPeerConnection? _peer;
  RTCDataChannel? _channel;
  StreamSubscription<Map<String, dynamic>>? _relaySubscription;
  bool _closed = false;
  bool _offerHandled = false;

  static List<Map<String, dynamic>> validateIceServers(
    dynamic value, {
    required String expectedMobileId,
  }) {
    if (!RegExp(r'^[0-9a-f]{32}
    final result = <Map<String, dynamic>>[];
    for (final entry in value) {
      if (entry is! Map<String, dynamic> ||
          entry.keys.toSet().difference({'urls', 'username', 'credential'}).isNotEmpty) {
        throw const MobileRelayException('ICE server entry contains unsupported fields');
      }
      final rawUrls = entry['urls'];
      if (rawUrls is List && rawUrls.any((url) => url is! String)) {
        throw const MobileRelayException('ICE server URLs must be text values');
      }
      final urls = rawUrls is String
          ? <String>[rawUrls]
          : rawUrls is List
              ? List<String>.from(rawUrls)
              : <String>[];
      if (urls.isEmpty || urls.length > 8 ||
          urls.any((url) => url.isEmpty || url.length > 512)) {
        throw const MobileRelayException('ICE server URLs are invalid');
      }
      var hasTurn = false;
      for (final url in urls) {
        final scheme = url.contains(':') ? url.substring(0, url.indexOf(':')).toLowerCase() : '';
        if (!{'stun', 'stuns', 'turn', 'turns'}.contains(scheme)) {
          throw const MobileRelayException('ICE server URL scheme is not allowed');
        }
        if (scheme == 'turn' || scheme == 'turns') hasTurn = true;
      }
      final normalized = <String, dynamic>{'urls': urls};
      if (hasTurn) {
        final username = entry['username'];
        final credential = entry['credential'];
        if (username is! String || credential is! String ||
            credential.isEmpty || credential.length > 512) {
          throw const MobileRelayException('TURN server requires bounded ephemeral credentials');
        }
        final match = RegExp(r'^([0-9]{10}):([0-9a-f]{32})
      } else if (entry.containsKey('username') || entry.containsKey('credential')) {
        throw const MobileRelayException('STUN entries must not contain credentials');
      }
      result.add(normalized);
    }
    return result;
  }

  Future<void> start() async {
    if (_closed) throw const MobileRelayException('WebRTC session is closed');
    if (_relaySubscription != null) {
      throw const MobileRelayException('WebRTC session has already started');
    }
    _relaySubscription = relay.frames.listen(
      _dispatchEnvelope,
      onError: (Object error, StackTrace stack) {
        _status('signaling_error');
        unawaited(close());
      },
    );
    // The desktop can send its offer immediately after relay peer_ready. Keep
    // frames received between relay authentication and this subscription.
    for (final envelope in relay.takePendingFrames()) {
      await _handleEnvelope(envelope);
    }
  }

  void _dispatchEnvelope(Map<String, dynamic> envelope) {
    unawaited(_handleEnvelope(envelope).catchError((Object error, StackTrace stack) {
      _status('signaling_error');
      unawaited(disconnectActive());
    }));
  }

  Future<void> _handleEnvelope(Map<String, dynamic> envelope) async {
    if (_closed) return;
    if (envelope['message_type'] != 'sdp.offer') {
      if (envelope['message_type'] == 'ice.complete') return;
      throw const MobileRelayException('Unexpected WebRTC signaling message');
    }
    if (_offerHandled) {
      throw const MobileRelayException('A second WebRTC offer was received');
    }
    final payload = envelope['payload'];
    if (payload is! Map<String, dynamic> ||
        payload.keys.toSet().difference({'type', 'sdp', 'ice_servers'}).isNotEmpty ||
        payload.length != 3 ||
        payload['type'] != 'offer' ||
        payload['sdp'] is! String ||
        utf8.encode(payload['sdp'] as String).length > _maxSdpBytes) {
      throw const MobileRelayException('WebRTC offer is malformed or exceeds its size limit');
    }
    final iceServers = validateIceServers(
      payload['ice_servers'],
      expectedMobileId: relay.mobileId,
    );
    _offerHandled = true;
    _status('creating_answer');

    final peer = await createPeerConnection({
      'iceServers': iceServers,
      'sdpSemantics': 'unified-plan',
    });
    _peer = peer;
    peer.onConnectionState = (state) => _status('connection_$state');
    peer.onIceConnectionState = (state) => _status('ice_$state');
    peer.onDataChannel = _attachDataChannel;

    final gatheringComplete = Completer<void>();
    peer.onIceGatheringState = (state) {
      if (state == RTCIceGatheringState.RTCIceGatheringStateComplete &&
          !gatheringComplete.isCompleted) {
        gatheringComplete.complete();
      }
    };

    await peer.setRemoteDescription(
      RTCSessionDescription(payload['sdp'] as String, 'offer'),
    );
    final answer = await peer.createAnswer();
    await peer.setLocalDescription(answer);
    if (peer.iceGatheringState != RTCIceGatheringState.RTCIceGatheringStateComplete) {
      await gatheringComplete.future.timeout(const Duration(seconds: 25));
    }
    final local = await peer.getLocalDescription();
    if (local == null || local.type != 'answer' || local.sdp == null ||
        utf8.encode(local.sdp!).length > _maxSdpBytes ||
        !local.sdp!.contains('a=candidate:')) {
      throw const MobileRelayException('WebRTC answer did not finish ICE candidate gathering');
    }
    await relay.sendSignaling(
      messageType: 'sdp.answer',
      payload: {'type': local.type, 'sdp': local.sdp},
    );
    _status('answer_sent');
  }

  void _attachDataChannel(RTCDataChannel channel) {
    if (channel.label != _transportChannelLabel || _channel != null) {
      unawaited(channel.close());
      _status('data_channel_rejected');
      return;
    }
    _channel = channel;
    channel.onDataChannelState = (state) => _status('data_channel_$state');
    channel.onMessage = (message) {
      if (message.isBinary || utf8.encode(message.text).length > _maxDataChannelMessageBytes) {
        _status('data_channel_message_rejected');
        return;
      }
      dynamic decoded;
      try {
        decoded = jsonDecode(message.text);
      } catch (_) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded is! Map<String, dynamic> ||
          decoded.keys.toSet().difference({'type', 'nonce'}).isNotEmpty ||
          decoded.length != 2 ||
          decoded['nonce'] is! String ||
          (decoded['nonce'] as String).length > 128) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded['type'] == 'transport.ping') {
        unawaited(channel.send(RTCDataChannelMessage(jsonEncode({
          'type': 'transport.pong',
          'nonce': decoded['nonce'],
        }))));
      } else if (decoded['type'] == 'transport.pong') {
        _status('transport_ping_received');
      } else {
        // No remote-control command is recognized or dispatched here.
        _status('data_channel_message_rejected');
      }
    };
  }

  Future<void> sendHealthPing() async {
    final channel = _channel;
    if (_closed || channel == null ||
        channel.state != RTCDataChannelState.RTCDataChannelOpen) {
      throw const MobileRelayException('WebRTC diagnostic channel is not open');
    }
    final nonce = Random.secure().nextInt(1 << 32).toRadixString(16);
    await channel.send(RTCDataChannelMessage(jsonEncode({
      'type': 'transport.ping',
      'nonce': nonce,
    })));
  }

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    await _relaySubscription?.cancel();
    _relaySubscription = null;
    final channel = _channel;
    _channel = null;
    await channel?.close();
    final peer = _peer;
    _peer = null;
    await peer?.close();
    await peer?.dispose();
    _status('closed');
  }

  void _status(String value) {
    try {
      onStatus?.call(value);
    } catch (_) {
      // Observability callbacks must not break WebRTC teardown or negotiation.
    }
  }
}
).hasMatch(expectedMobileId) ||
        value is! List || value.length > 8) {
      throw const MobileRelayException('ICE server configuration or mobile identity is invalid');
    }
    final result = <Map<String, dynamic>>[];
    for (final entry in value) {
      if (entry is! Map<String, dynamic> ||
          entry.keys.toSet().difference({'urls', 'username', 'credential'}).isNotEmpty) {
        throw const MobileRelayException('ICE server entry contains unsupported fields');
      }
      final rawUrls = entry['urls'];
      if (rawUrls is List && rawUrls.any((url) => url is! String)) {
        throw const MobileRelayException('ICE server URLs must be text values');
      }
      final urls = rawUrls is String
          ? <String>[rawUrls]
          : rawUrls is List
              ? List<String>.from(rawUrls)
              : <String>[];
      if (urls.isEmpty || urls.length > 8 ||
          urls.any((url) => url.isEmpty || url.length > 512)) {
        throw const MobileRelayException('ICE server URLs are invalid');
      }
      var hasTurn = false;
      for (final url in urls) {
        final scheme = url.contains(':') ? url.substring(0, url.indexOf(':')).toLowerCase() : '';
        if (!{'stun', 'stuns', 'turn', 'turns'}.contains(scheme)) {
          throw const MobileRelayException('ICE server URL scheme is not allowed');
        }
        if (scheme == 'turn' || scheme == 'turns') hasTurn = true;
      }
      final normalized = <String, dynamic>{'urls': urls};
      if (hasTurn) {
        final username = entry['username'];
        final credential = entry['credential'];
        if (username is! String || username.isEmpty || username.length > 256 ||
            credential is! String || credential.isEmpty || credential.length > 512) {
          throw const MobileRelayException('TURN server requires bounded ephemeral credentials');
        }
        normalized['username'] = username;
        normalized['credential'] = credential;
      } else if (entry.containsKey('username') || entry.containsKey('credential')) {
        throw const MobileRelayException('STUN entries must not contain credentials');
      }
      result.add(normalized);
    }
    return result;
  }

  Future<void> start() async {
    if (_closed) throw const MobileRelayException('WebRTC session is closed');
    if (_relaySubscription != null) {
      throw const MobileRelayException('WebRTC session has already started');
    }
    _relaySubscription = relay.frames.listen(
      _dispatchEnvelope,
      onError: (Object error, StackTrace stack) {
        _status('signaling_error');
        unawaited(close());
      },
    );
    // The desktop can send its offer immediately after relay peer_ready. Keep
    // frames received between relay authentication and this subscription.
    for (final envelope in relay.takePendingFrames()) {
      await _handleEnvelope(envelope);
    }
  }

  void _dispatchEnvelope(Map<String, dynamic> envelope) {
    unawaited(_handleEnvelope(envelope).catchError((Object error, StackTrace stack) {
      _status('signaling_error');
      unawaited(disconnectActive());
    }));
  }

  Future<void> _handleEnvelope(Map<String, dynamic> envelope) async {
    if (_closed) return;
    if (envelope['message_type'] != 'sdp.offer') {
      if (envelope['message_type'] == 'ice.complete') return;
      throw const MobileRelayException('Unexpected WebRTC signaling message');
    }
    if (_offerHandled) {
      throw const MobileRelayException('A second WebRTC offer was received');
    }
    final payload = envelope['payload'];
    if (payload is! Map<String, dynamic> ||
        payload.keys.toSet().difference({'type', 'sdp', 'ice_servers'}).isNotEmpty ||
        payload.length != 3 ||
        payload['type'] != 'offer' ||
        payload['sdp'] is! String ||
        utf8.encode(payload['sdp'] as String).length > _maxSdpBytes) {
      throw const MobileRelayException('WebRTC offer is malformed or exceeds its size limit');
    }
    final iceServers = validateIceServers(payload['ice_servers']);
    _offerHandled = true;
    _status('creating_answer');

    final peer = await createPeerConnection({
      'iceServers': iceServers,
      'sdpSemantics': 'unified-plan',
    });
    _peer = peer;
    peer.onConnectionState = (state) => _status('connection_$state');
    peer.onIceConnectionState = (state) => _status('ice_$state');
    peer.onDataChannel = _attachDataChannel;

    final gatheringComplete = Completer<void>();
    peer.onIceGatheringState = (state) {
      if (state == RTCIceGatheringState.RTCIceGatheringStateComplete &&
          !gatheringComplete.isCompleted) {
        gatheringComplete.complete();
      }
    };

    await peer.setRemoteDescription(
      RTCSessionDescription(payload['sdp'] as String, 'offer'),
    );
    final answer = await peer.createAnswer();
    await peer.setLocalDescription(answer);
    if (peer.iceGatheringState != RTCIceGatheringState.RTCIceGatheringStateComplete) {
      await gatheringComplete.future.timeout(const Duration(seconds: 25));
    }
    final local = await peer.getLocalDescription();
    if (local == null || local.type != 'answer' || local.sdp == null ||
        utf8.encode(local.sdp!).length > _maxSdpBytes ||
        !local.sdp!.contains('a=candidate:')) {
      throw const MobileRelayException('WebRTC answer did not finish ICE candidate gathering');
    }
    await relay.sendSignaling(
      messageType: 'sdp.answer',
      payload: {'type': local.type, 'sdp': local.sdp},
    );
    _status('answer_sent');
  }

  void _attachDataChannel(RTCDataChannel channel) {
    if (channel.label != _transportChannelLabel || _channel != null) {
      unawaited(channel.close());
      _status('data_channel_rejected');
      return;
    }
    _channel = channel;
    channel.onDataChannelState = (state) => _status('data_channel_$state');
    channel.onMessage = (message) {
      if (message.isBinary || utf8.encode(message.text).length > _maxDataChannelMessageBytes) {
        _status('data_channel_message_rejected');
        return;
      }
      dynamic decoded;
      try {
        decoded = jsonDecode(message.text);
      } catch (_) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded is! Map<String, dynamic> ||
          decoded.keys.toSet().difference({'type', 'nonce'}).isNotEmpty ||
          decoded.length != 2 ||
          decoded['nonce'] is! String ||
          (decoded['nonce'] as String).length > 128) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded['type'] == 'transport.ping') {
        unawaited(channel.send(RTCDataChannelMessage(jsonEncode({
          'type': 'transport.pong',
          'nonce': decoded['nonce'],
        }))));
      } else if (decoded['type'] == 'transport.pong') {
        _status('transport_ping_received');
      } else {
        // No remote-control command is recognized or dispatched here.
        _status('data_channel_message_rejected');
      }
    };
  }

  Future<void> sendHealthPing() async {
    final channel = _channel;
    if (_closed || channel == null ||
        channel.state != RTCDataChannelState.RTCDataChannelOpen) {
      throw const MobileRelayException('WebRTC diagnostic channel is not open');
    }
    final nonce = Random.secure().nextInt(1 << 32).toRadixString(16);
    await channel.send(RTCDataChannelMessage(jsonEncode({
      'type': 'transport.ping',
      'nonce': nonce,
    })));
  }

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    await _relaySubscription?.cancel();
    _relaySubscription = null;
    final channel = _channel;
    _channel = null;
    await channel?.close();
    final peer = _peer;
    _peer = null;
    await peer?.close();
    await peer?.dispose();
    _status('closed');
  }

  void _status(String value) {
    try {
      onStatus?.call(value);
    } catch (_) {
      // Observability callbacks must not break WebRTC teardown or negotiation.
    }
  }
}
).firstMatch(username);
        final expiry = match == null ? null : int.tryParse(match.group(1)!);
        final nowSeconds = DateTime.now().millisecondsSinceEpoch ~/ 1000;
        if (match == null || match.group(2) != expectedMobileId ||
            expiry == null || expiry <= nowSeconds ||
            expiry > nowSeconds + 8 * 60 * 60 + 300) {
          throw const MobileRelayException('TURN credentials are not ephemeral and bound to this phone');
        }
        normalized['username'] = username;
        normalized['credential'] = credential;
      } else if (entry.containsKey('username') || entry.containsKey('credential')) {
        throw const MobileRelayException('STUN entries must not contain credentials');
      }
      result.add(normalized);
    }
    return result;
  }

  Future<void> start() async {
    if (_closed) throw const MobileRelayException('WebRTC session is closed');
    if (_relaySubscription != null) {
      throw const MobileRelayException('WebRTC session has already started');
    }
    _relaySubscription = relay.frames.listen(
      _dispatchEnvelope,
      onError: (Object error, StackTrace stack) {
        _status('signaling_error');
        unawaited(close());
      },
    );
    // The desktop can send its offer immediately after relay peer_ready. Keep
    // frames received between relay authentication and this subscription.
    for (final envelope in relay.takePendingFrames()) {
      await _handleEnvelope(envelope);
    }
  }

  void _dispatchEnvelope(Map<String, dynamic> envelope) {
    unawaited(_handleEnvelope(envelope).catchError((Object error, StackTrace stack) {
      _status('signaling_error');
      unawaited(disconnectActive());
    }));
  }

  Future<void> _handleEnvelope(Map<String, dynamic> envelope) async {
    if (_closed) return;
    if (envelope['message_type'] != 'sdp.offer') {
      if (envelope['message_type'] == 'ice.complete') return;
      throw const MobileRelayException('Unexpected WebRTC signaling message');
    }
    if (_offerHandled) {
      throw const MobileRelayException('A second WebRTC offer was received');
    }
    final payload = envelope['payload'];
    if (payload is! Map<String, dynamic> ||
        payload.keys.toSet().difference({'type', 'sdp', 'ice_servers'}).isNotEmpty ||
        payload.length != 3 ||
        payload['type'] != 'offer' ||
        payload['sdp'] is! String ||
        utf8.encode(payload['sdp'] as String).length > _maxSdpBytes) {
      throw const MobileRelayException('WebRTC offer is malformed or exceeds its size limit');
    }
    final iceServers = validateIceServers(payload['ice_servers']);
    _offerHandled = true;
    _status('creating_answer');

    final peer = await createPeerConnection({
      'iceServers': iceServers,
      'sdpSemantics': 'unified-plan',
    });
    _peer = peer;
    peer.onConnectionState = (state) => _status('connection_$state');
    peer.onIceConnectionState = (state) => _status('ice_$state');
    peer.onDataChannel = _attachDataChannel;

    final gatheringComplete = Completer<void>();
    peer.onIceGatheringState = (state) {
      if (state == RTCIceGatheringState.RTCIceGatheringStateComplete &&
          !gatheringComplete.isCompleted) {
        gatheringComplete.complete();
      }
    };

    await peer.setRemoteDescription(
      RTCSessionDescription(payload['sdp'] as String, 'offer'),
    );
    final answer = await peer.createAnswer();
    await peer.setLocalDescription(answer);
    if (peer.iceGatheringState != RTCIceGatheringState.RTCIceGatheringStateComplete) {
      await gatheringComplete.future.timeout(const Duration(seconds: 25));
    }
    final local = await peer.getLocalDescription();
    if (local == null || local.type != 'answer' || local.sdp == null ||
        utf8.encode(local.sdp!).length > _maxSdpBytes ||
        !local.sdp!.contains('a=candidate:')) {
      throw const MobileRelayException('WebRTC answer did not finish ICE candidate gathering');
    }
    await relay.sendSignaling(
      messageType: 'sdp.answer',
      payload: {'type': local.type, 'sdp': local.sdp},
    );
    _status('answer_sent');
  }

  void _attachDataChannel(RTCDataChannel channel) {
    if (channel.label != _transportChannelLabel || _channel != null) {
      unawaited(channel.close());
      _status('data_channel_rejected');
      return;
    }
    _channel = channel;
    channel.onDataChannelState = (state) => _status('data_channel_$state');
    channel.onMessage = (message) {
      if (message.isBinary || utf8.encode(message.text).length > _maxDataChannelMessageBytes) {
        _status('data_channel_message_rejected');
        return;
      }
      dynamic decoded;
      try {
        decoded = jsonDecode(message.text);
      } catch (_) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded is! Map<String, dynamic> ||
          decoded.keys.toSet().difference({'type', 'nonce'}).isNotEmpty ||
          decoded.length != 2 ||
          decoded['nonce'] is! String ||
          (decoded['nonce'] as String).length > 128) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded['type'] == 'transport.ping') {
        unawaited(channel.send(RTCDataChannelMessage(jsonEncode({
          'type': 'transport.pong',
          'nonce': decoded['nonce'],
        }))));
      } else if (decoded['type'] == 'transport.pong') {
        _status('transport_ping_received');
      } else {
        // No remote-control command is recognized or dispatched here.
        _status('data_channel_message_rejected');
      }
    };
  }

  Future<void> sendHealthPing() async {
    final channel = _channel;
    if (_closed || channel == null ||
        channel.state != RTCDataChannelState.RTCDataChannelOpen) {
      throw const MobileRelayException('WebRTC diagnostic channel is not open');
    }
    final nonce = Random.secure().nextInt(1 << 32).toRadixString(16);
    await channel.send(RTCDataChannelMessage(jsonEncode({
      'type': 'transport.ping',
      'nonce': nonce,
    })));
  }

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    await _relaySubscription?.cancel();
    _relaySubscription = null;
    final channel = _channel;
    _channel = null;
    await channel?.close();
    final peer = _peer;
    _peer = null;
    await peer?.close();
    await peer?.dispose();
    _status('closed');
  }

  void _status(String value) {
    try {
      onStatus?.call(value);
    } catch (_) {
      // Observability callbacks must not break WebRTC teardown or negotiation.
    }
  }
}
).hasMatch(expectedMobileId) ||
        value is! List || value.length > 8) {
      throw const MobileRelayException('ICE server configuration or mobile identity is invalid');
    }
    final result = <Map<String, dynamic>>[];
    for (final entry in value) {
      if (entry is! Map<String, dynamic> ||
          entry.keys.toSet().difference({'urls', 'username', 'credential'}).isNotEmpty) {
        throw const MobileRelayException('ICE server entry contains unsupported fields');
      }
      final rawUrls = entry['urls'];
      if (rawUrls is List && rawUrls.any((url) => url is! String)) {
        throw const MobileRelayException('ICE server URLs must be text values');
      }
      final urls = rawUrls is String
          ? <String>[rawUrls]
          : rawUrls is List
              ? List<String>.from(rawUrls)
              : <String>[];
      if (urls.isEmpty || urls.length > 8 ||
          urls.any((url) => url.isEmpty || url.length > 512)) {
        throw const MobileRelayException('ICE server URLs are invalid');
      }
      var hasTurn = false;
      for (final url in urls) {
        final scheme = url.contains(':') ? url.substring(0, url.indexOf(':')).toLowerCase() : '';
        if (!{'stun', 'stuns', 'turn', 'turns'}.contains(scheme)) {
          throw const MobileRelayException('ICE server URL scheme is not allowed');
        }
        if (scheme == 'turn' || scheme == 'turns') hasTurn = true;
      }
      final normalized = <String, dynamic>{'urls': urls};
      if (hasTurn) {
        final username = entry['username'];
        final credential = entry['credential'];
        if (username is! String || username.isEmpty || username.length > 256 ||
            credential is! String || credential.isEmpty || credential.length > 512) {
          throw const MobileRelayException('TURN server requires bounded ephemeral credentials');
        }
        normalized['username'] = username;
        normalized['credential'] = credential;
      } else if (entry.containsKey('username') || entry.containsKey('credential')) {
        throw const MobileRelayException('STUN entries must not contain credentials');
      }
      result.add(normalized);
    }
    return result;
  }

  Future<void> start() async {
    if (_closed) throw const MobileRelayException('WebRTC session is closed');
    if (_relaySubscription != null) {
      throw const MobileRelayException('WebRTC session has already started');
    }
    _relaySubscription = relay.frames.listen(
      _dispatchEnvelope,
      onError: (Object error, StackTrace stack) {
        _status('signaling_error');
        unawaited(close());
      },
    );
    // The desktop can send its offer immediately after relay peer_ready. Keep
    // frames received between relay authentication and this subscription.
    for (final envelope in relay.takePendingFrames()) {
      await _handleEnvelope(envelope);
    }
  }

  void _dispatchEnvelope(Map<String, dynamic> envelope) {
    unawaited(_handleEnvelope(envelope).catchError((Object error, StackTrace stack) {
      _status('signaling_error');
      unawaited(disconnectActive());
    }));
  }

  Future<void> _handleEnvelope(Map<String, dynamic> envelope) async {
    if (_closed) return;
    if (envelope['message_type'] != 'sdp.offer') {
      if (envelope['message_type'] == 'ice.complete') return;
      throw const MobileRelayException('Unexpected WebRTC signaling message');
    }
    if (_offerHandled) {
      throw const MobileRelayException('A second WebRTC offer was received');
    }
    final payload = envelope['payload'];
    if (payload is! Map<String, dynamic> ||
        payload.keys.toSet().difference({'type', 'sdp', 'ice_servers'}).isNotEmpty ||
        payload.length != 3 ||
        payload['type'] != 'offer' ||
        payload['sdp'] is! String ||
        utf8.encode(payload['sdp'] as String).length > _maxSdpBytes) {
      throw const MobileRelayException('WebRTC offer is malformed or exceeds its size limit');
    }
    final iceServers = validateIceServers(payload['ice_servers']);
    _offerHandled = true;
    _status('creating_answer');

    final peer = await createPeerConnection({
      'iceServers': iceServers,
      'sdpSemantics': 'unified-plan',
    });
    _peer = peer;
    peer.onConnectionState = (state) => _status('connection_$state');
    peer.onIceConnectionState = (state) => _status('ice_$state');
    peer.onDataChannel = _attachDataChannel;

    final gatheringComplete = Completer<void>();
    peer.onIceGatheringState = (state) {
      if (state == RTCIceGatheringState.RTCIceGatheringStateComplete &&
          !gatheringComplete.isCompleted) {
        gatheringComplete.complete();
      }
    };

    await peer.setRemoteDescription(
      RTCSessionDescription(payload['sdp'] as String, 'offer'),
    );
    final answer = await peer.createAnswer();
    await peer.setLocalDescription(answer);
    if (peer.iceGatheringState != RTCIceGatheringState.RTCIceGatheringStateComplete) {
      await gatheringComplete.future.timeout(const Duration(seconds: 25));
    }
    final local = await peer.getLocalDescription();
    if (local == null || local.type != 'answer' || local.sdp == null ||
        utf8.encode(local.sdp!).length > _maxSdpBytes ||
        !local.sdp!.contains('a=candidate:')) {
      throw const MobileRelayException('WebRTC answer did not finish ICE candidate gathering');
    }
    await relay.sendSignaling(
      messageType: 'sdp.answer',
      payload: {'type': local.type, 'sdp': local.sdp},
    );
    _status('answer_sent');
  }

  void _attachDataChannel(RTCDataChannel channel) {
    if (channel.label != _transportChannelLabel || _channel != null) {
      unawaited(channel.close());
      _status('data_channel_rejected');
      return;
    }
    _channel = channel;
    channel.onDataChannelState = (state) => _status('data_channel_$state');
    channel.onMessage = (message) {
      if (message.isBinary || utf8.encode(message.text).length > _maxDataChannelMessageBytes) {
        _status('data_channel_message_rejected');
        return;
      }
      dynamic decoded;
      try {
        decoded = jsonDecode(message.text);
      } catch (_) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded is! Map<String, dynamic> ||
          decoded.keys.toSet().difference({'type', 'nonce'}).isNotEmpty ||
          decoded.length != 2 ||
          decoded['nonce'] is! String ||
          (decoded['nonce'] as String).length > 128) {
        _status('data_channel_message_rejected');
        return;
      }
      if (decoded['type'] == 'transport.ping') {
        unawaited(channel.send(RTCDataChannelMessage(jsonEncode({
          'type': 'transport.pong',
          'nonce': decoded['nonce'],
        }))));
      } else if (decoded['type'] == 'transport.pong') {
        _status('transport_ping_received');
      } else {
        // No remote-control command is recognized or dispatched here.
        _status('data_channel_message_rejected');
      }
    };
  }

  Future<void> sendHealthPing() async {
    final channel = _channel;
    if (_closed || channel == null ||
        channel.state != RTCDataChannelState.RTCDataChannelOpen) {
      throw const MobileRelayException('WebRTC diagnostic channel is not open');
    }
    final nonce = Random.secure().nextInt(1 << 32).toRadixString(16);
    await channel.send(RTCDataChannelMessage(jsonEncode({
      'type': 'transport.ping',
      'nonce': nonce,
    })));
  }

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    await _relaySubscription?.cancel();
    _relaySubscription = null;
    final channel = _channel;
    _channel = null;
    await channel?.close();
    final peer = _peer;
    _peer = null;
    await peer?.close();
    await peer?.dispose();
    _status('closed');
  }

  void _status(String value) {
    try {
      onStatus?.call(value);
    } catch (_) {
      // Observability callbacks must not break WebRTC teardown or negotiation.
    }
  }
}
