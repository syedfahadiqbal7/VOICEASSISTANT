import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/foundation.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart';

import 'mobile_identity_service.dart';
import 'remote_channel_frame.dart';
import 'remote_channel_handshake.dart';
import 'remote_signaling_service.dart';

/// Mobile-side WebRTC transport for the authenticated remote-session flow.
///
/// The DataChannel performs a signed ephemeral handshake and encrypted finish
/// exchange. Application commands remain disabled pending authorization.
class MobileWebRtcPeer {
  MobileWebRtcPeer({
    required this.iceServers,
    required this.signaling,
    required this.identity,
    required this.sessionId,
    required this.mobileDeviceId,
    required this.desktopIdentityId,
    required this.desktopPublicKey,
    required this.isSessionAuthorized,
    this.onStateChanged,
    this.onError,
  });

  final List<Map<String, dynamic>> iceServers;
  final RemoteSignalingService signaling;
  final MobileIdentityService identity;
  final String sessionId;
  final String mobileDeviceId;
  final String desktopIdentityId;
  final String desktopPublicKey;
  final Future<bool> Function() isSessionAuthorized;
  final VoidCallback? onStateChanged;
  final void Function(Object error)? onError;

  RTCPeerConnection? _peer;
  RTCDataChannel? _dataChannel;
  StreamSubscription<RTCDataChannelState>? _channelStateSubscription;
  StreamSubscription<RTCDataChannelMessage>? _messageSubscription;
  final List<RTCIceCandidate> _pendingCandidates = [];
  final List<RTCIceCandidate> _localCandidatesBeforeOffer = [];
  Future<void> _signalingQueue = Future<void>.value();
  bool _localDescriptionSent = false;
  bool _closed = false;
  bool _creatingOffer = false;
  String _channelProtocolState = 'awaiting_server_hello';
  MobileRemoteChannelHandshake? _channelHandshake;
  RemoteChannelFrameCodec? _outboundFrameCodec;
  RemoteChannelFrameCodec? _inboundFrameCodec;
  Future<void> _channelMessageQueue = Future<void>.value();
  String? _handshakeId;
  Timer? _channelHandshakeTimer;
  Timer? _connectionRecoveryTimer;

  bool get isConnected =>
      !_closed && _peer?.connectionState == RTCPeerConnectionState.RTCPeerConnectionStateConnected;
  bool get isDataChannelOpen =>
      !_closed && _dataChannel?.state == RTCDataChannelState.RTCDataChannelOpen;

  Future<void> startAsOfferer() async {
    if (_closed || _peer != null || _creatingOffer) {
      throw StateError('WebRTC peer is already started or closed');
    }
    if (!signaling.isConnected) {
      throw StateError('Authenticated remote signaling is not connected');
    }
    if (iceServers.isEmpty || iceServers.length > 8) {
      throw const FormatException('Validated ICE server configuration is unavailable');
    }
    _creatingOffer = true;
    try {
      final peer = await createPeerConnection({
        'iceServers': iceServers,
        'sdpSemantics': 'unified-plan',
        'iceCandidatePoolSize': 2,
        'bundlePolicy': 'max-bundle',
        'rtcpMuxPolicy': 'require',
      });
      if (_closed) {
        await peer.close();
        await peer.dispose();
        return;
      }
      _peer = peer;
      peer.onIceCandidate = (candidate) {
        if (_closed || candidate.candidate == null || candidate.candidate!.isEmpty) return;
        if (!_localDescriptionSent) {
          if (_localCandidatesBeforeOffer.length < 128) {
            _localCandidatesBeforeOffer.add(candidate);
          } else {
            onError?.call(StateError('Local ICE candidate queue exceeded its limit'));
          }
          return;
        }
        unawaited(_sendCandidate(candidate));
      };
      peer.onConnectionState = _handlePeerConnectionState;
      peer.onIceConnectionState = (_) => onStateChanged?.call();
      peer.onDataChannel = _attachDataChannel;

      final channel = await peer.createDataChannel(
        'voiceassistant-control-v1',
        RTCDataChannelInit()
          ..ordered = true
          ..negotiated = false,
      );
      _attachDataChannel(channel);

      final offer = await peer.createOffer();
      if (offer.sdp == null || offer.sdp!.isEmpty || offer.sdp!.length > 256 * 1024) {
        throw const FormatException('WebRTC generated an invalid SDP offer');
      }
      await peer.setLocalDescription(offer);
      await signaling.send(
        messageType: 'sdp.offer',
        payload: {'type': 'offer', 'sdp': offer.sdp},
      );
      _localDescriptionSent = true;
      for (final candidate in List<RTCIceCandidate>.from(_localCandidatesBeforeOffer)) {
        await _sendCandidate(candidate);
      }
      _localCandidatesBeforeOffer.clear();
    } catch (error) {
      onError?.call(error);
      await close();
      rethrow;
    } finally {
      _creatingOffer = false;
    }
  }

  Future<void> handleSignalingEnvelope(Map<String, dynamic> envelope) {
    final operation = _signalingQueue.then((_) => _handleSignalingEnvelope(envelope));
    _signalingQueue = operation.catchError((Object _) {});
    return operation;
  }

  Future<void> _handleSignalingEnvelope(Map<String, dynamic> envelope) async {
    if (_closed) return;
    final type = envelope['message_type'];
    final payload = envelope['payload'];
    if (payload is! Map) {
      throw const FormatException('WebRTC signaling payload must be an object');
    }
    final data = Map<String, dynamic>.from(payload);
    switch (type) {
      case 'sdp.answer':
        final sdp = data['sdp'];
        if (data['type'] != 'answer' || sdp is! String || sdp.isEmpty || sdp.length > 256 * 1024) {
          throw const FormatException('Remote WebRTC SDP answer is invalid');
        }
        final peer = _peer;
        if (peer == null) throw StateError('Received SDP answer before creating an offer');
        await peer.setRemoteDescription(RTCSessionDescription(sdp, 'answer'));
        for (final candidate in List<RTCIceCandidate>.from(_pendingCandidates)) {
          await peer.addCandidate(candidate);
        }
        _pendingCandidates.clear();
        onStateChanged?.call();
        break;
      case 'ice.candidate':
        final candidate = parseRemoteIceCandidate(data);
        final peer = _peer;
        if (peer == null || await peer.getRemoteDescription() == null) {
          if (_pendingCandidates.length >= 128) {
            throw const FormatException('Too many ICE candidates arrived before the SDP answer');
          }
          _pendingCandidates.add(candidate);
        } else {
          await peer.addCandidate(candidate);
        }
        break;
      case 'session.end':
        await close();
        break;
      case 'sdp.offer':
        throw StateError('Mobile peer is configured as offerer; renegotiation offers are not accepted');
      default:
        throw const FormatException('Unsupported WebRTC signaling message');
    }
  }

  void _handlePeerConnectionState(RTCPeerConnectionState state) {
    onStateChanged?.call();
    if (_closed) return;
    if (state == RTCPeerConnectionState.RTCPeerConnectionStateConnected) {
      _connectionRecoveryTimer?.cancel();
      _connectionRecoveryTimer = null;
      return;
    }
    if (state == RTCPeerConnectionState.RTCPeerConnectionStateDisconnected) {
      _connectionRecoveryTimer ??= Timer(const Duration(seconds: 8), () {
        _connectionRecoveryTimer = null;
        if (_closed) return;
        final current = _peer?.connectionState;
        if (current == RTCPeerConnectionState.RTCPeerConnectionStateDisconnected) {
          onError?.call(TimeoutException(
            'WebRTC connection did not recover within the grace period',
          ));
          unawaited(close());
        }
      });
      return;
    }
    if (state == RTCPeerConnectionState.RTCPeerConnectionStateFailed ||
        state == RTCPeerConnectionState.RTCPeerConnectionStateClosed) {
      _connectionRecoveryTimer?.cancel();
      _connectionRecoveryTimer = null;
      unawaited(close());
    }
  }

  Future<void> _sendCandidate(RTCIceCandidate candidate) async {
    try {
      await signaling.send(
        messageType: 'ice.candidate',
        payload: {
          'candidate': candidate.candidate,
          'sdp_mid': candidate.sdpMid,
          'sdp_m_line_index': candidate.sdpMLineIndex,
        },
      );
    } catch (error) {
      if (!_closed) onError?.call(error);
    }
  }

  void _attachDataChannel(RTCDataChannel channel) {
    if (_closed) {
      unawaited(channel.close());
      return;
    }
    if (_dataChannel != null && !identical(_dataChannel, channel)) {
      unawaited(channel.close());
      onError?.call(StateError('Unexpected duplicate WebRTC DataChannel'));
      return;
    }
    _dataChannel = channel;
    _channelProtocolState = 'awaiting_server_hello';
    _channelStateSubscription = channel.stateChangeStream.listen((_) {
      onStateChanged?.call();
      if (channel.state == RTCDataChannelState.RTCDataChannelOpen) {
        unawaited(_beginChannelHandshake());
      }
    });
    _messageSubscription = channel.messageStream.listen((message) {
      final operation = _channelMessageQueue.then((_) => _handleChannelMessage(message));
      _channelMessageQueue = operation.catchError((Object _) {});
      unawaited(operation);
    });
    if (channel.state == RTCDataChannelState.RTCDataChannelOpen) {
      unawaited(_beginChannelHandshake());
    }
    onStateChanged?.call();
  }

  Future<bool> _authorized() async {
    if (_closed || !signaling.isConnected) return false;
    try {
      return await isSessionAuthorized();
    } catch (_) {
      return false;
    }
  }

  Future<void> _beginChannelHandshake() async {
    if (_closed || _channelHandshake != null ||
        _channelProtocolState != 'awaiting_server_hello') return;
    _channelHandshakeTimer?.cancel();
    _channelHandshakeTimer = Timer(const Duration(seconds: 15), () {
      if (_closed || _channelProtocolState == 'established') return;
      final error = TimeoutException('Remote DataChannel handshake timed out');
      onError?.call(error);
      unawaited(close());
    });
    try {
      if (!await _authorized()) {
        throw StateError('Remote session is no longer authorized');
      }
      final handshake = MobileRemoteChannelHandshake(
        identity: identity,
        sessionId: sessionId,
        mobileDeviceId: mobileDeviceId,
        desktopIdentityId: desktopIdentityId,
        desktopPublicKey: desktopPublicKey,
      );
      _channelHandshake = handshake;
      final hello = await handshake.createClientHello();
      if (!await _authorized()) {
        throw StateError('Remote session was revoked before client_hello');
      }
      final channel = _dataChannel;
      if (channel == null || channel.state != RTCDataChannelState.RTCDataChannelOpen) {
        throw StateError('DataChannel closed before handshake');
      }
      _handshakeId = hello['handshake_id'] as String;
      await channel.send(RTCDataChannelMessage(jsonEncode(hello)));
    } catch (error) {
      onError?.call(error);
      await close();
    }
  }

  Future<void> _handleChannelMessage(RTCDataChannelMessage message) async {
    try {
      if (!await _authorized()) {
        throw StateError('Remote session was revoked before DataChannel frame processing');
      }
      final channel = _dataChannel;
      if (channel == null || channel.state != RTCDataChannelState.RTCDataChannelOpen) {
        throw StateError('DataChannel is not open');
      }
      if (_channelProtocolState == 'awaiting_server_hello') {
        if (message.isBinary || message.text.length > 4096) {
          throw const FormatException('Expected a bounded server_hello text message');
        }
        final decoded = jsonDecode(message.text);
        if (decoded is! Map<String, dynamic>) {
          throw const FormatException('Server hello must be a JSON object');
        }
        final handshake = _channelHandshake;
        if (handshake == null) {
          throw StateError('Client handshake has not been initialized');
        }
        final keys = await handshake.acceptServerHello(decoded);
        if (!await _authorized()) {
          throw StateError('Remote session was revoked during server_hello verification');
        }
        _outboundFrameCodec = RemoteChannelFrameCodec(
          key: keys.mobileToDesktop,
          direction: 0,
        );
        _inboundFrameCodec = RemoteChannelFrameCodec(
          key: keys.desktopToMobile,
          direction: 1,
        );
        final finish = await _outboundFrameCodec!.encode(
          utf8.encode(jsonEncode({
            'type': 'client_finish',
            'handshake_id': _handshakeId,
          })),
        );
        if (!await _authorized()) {
          throw StateError('Remote session was revoked before client_finish');
        }
        _channelProtocolState = 'awaiting_server_finish';
        await channel.send(RTCDataChannelMessage.fromBinary(Uint8List.fromList(finish)));
        return;
      }

      if (_channelProtocolState == 'awaiting_server_finish') {
        if (!message.isBinary || _inboundFrameCodec == null) {
          throw const FormatException('Expected an encrypted server_finish frame');
        }
        if (!await _authorized()) {
          throw StateError('Remote session was revoked before server_finish verification');
        }
        final decoded = await _inboundFrameCodec!.decode(message.binary);
        final finish = jsonDecode(utf8.decode(decoded.plaintext));
        if (finish is! Map<String, dynamic> ||
            finish.length != 2 ||
            finish['type'] != 'server_finish' ||
            finish['handshake_id'] != _handshakeId) {
          throw const FormatException('Encrypted server_finish confirmation is invalid');
        }
        if (!await _authorized()) {
          throw StateError('Remote session was revoked before client acknowledgement');
        }
        final acknowledgement = await _outboundFrameCodec!.encode(
          utf8.encode(jsonEncode({
            'type': 'client_ack',
            'handshake_id': _handshakeId,
          })),
        );
        if (!await _authorized()) {
          throw StateError('Remote session was revoked before client acknowledgement');
        }
        _channelProtocolState = 'established';
        _channelHandshakeTimer?.cancel();
        _channelHandshakeTimer = null;
        await channel.send(RTCDataChannelMessage.fromBinary(
          Uint8List.fromList(acknowledgement),
        ));
        onStateChanged?.call();
        return;
      }

      if (_channelProtocolState == 'established') {
        if (!message.isBinary || _inboundFrameCodec == null) {
          throw const FormatException('Only authenticated AEAD frames are accepted');
        }
        if (!await _authorized()) {
          throw StateError('Remote session was revoked before authenticated frame processing');
        }
        final decoded = await _inboundFrameCodec!.decode(message.binary);
        // Authenticated application traffic is still discarded until the
        // independent command allowlist, RBAC and human-approval gate exists.
        debugPrint('Discarded authenticated remote frame sequence ${decoded.sequence}');
        return;
      }
      throw StateError('Remote-channel protocol state is invalid');
    } catch (error) {
      onError?.call(error);
      await close();
    }
  }

  @visibleForTesting
  static RTCIceCandidate parseRemoteIceCandidate(Map<String, dynamic> payload) {
    const keys = {'candidate', 'sdp_mid', 'sdp_m_line_index'};
    if (payload.keys.toSet().difference(keys).isNotEmpty ||
        payload.keys.toSet().length != keys.length ||
        payload['candidate'] is! String ||
        (payload['candidate'] as String).isEmpty ||
        (payload['candidate'] as String).length > 4096 ||
        (payload['sdp_mid'] != null && payload['sdp_mid'] is! String) ||
        (payload['sdp_mid'] is String && (payload['sdp_mid'] as String).length > 256) ||
        (payload['sdp_m_line_index'] != null && payload['sdp_m_line_index'] is! int) ||
        (payload['sdp_m_line_index'] is int && (payload['sdp_m_line_index'] as int) < 0)) {
      throw const FormatException('Remote ICE candidate is malformed');
    }
    return RTCIceCandidate(
      payload['candidate'] as String,
      payload['sdp_mid'] as String?,
      payload['sdp_m_line_index'] as int?,
    );
  }

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    _connectionRecoveryTimer?.cancel();
    _connectionRecoveryTimer = null;
    _channelHandshakeTimer?.cancel();
    _channelHandshakeTimer = null;
    await _channelStateSubscription?.cancel();
    await _messageSubscription?.cancel();
    _channelStateSubscription = null;
    _messageSubscription = null;
    final channel = _dataChannel;
    _dataChannel = null;
    try {
      await channel?.close();
    } catch (_) {}
    final peer = _peer;
    _peer = null;
    if (peer != null) {
      try {
        await peer.close();
      } finally {
        await peer.dispose();
      }
    }
    _pendingCandidates.clear();
    _localCandidatesBeforeOffer.clear();
    _channelProtocolState = 'closed';
    _channelHandshake = null;
    _outboundFrameCodec = null;
    _inboundFrameCodec = null;
    _handshakeId = null;
    onStateChanged?.call();
  }
}
