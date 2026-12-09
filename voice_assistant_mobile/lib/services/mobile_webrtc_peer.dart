import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart';

import 'remote_signaling_service.dart';

/// Mobile-side WebRTC transport for the authenticated remote-session flow.
///
/// The DataChannel is deliberately transport-only: application data is not
/// surfaced or sent until the separate ephemeral-key/AEAD handshake is added.
class MobileWebRtcPeer {
  MobileWebRtcPeer({
    required this.iceServers,
    required this.signaling,
    this.onStateChanged,
    this.onError,
  });

  final List<Map<String, dynamic>> iceServers;
  final RemoteSignalingService signaling;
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
      peer.onConnectionState = (_) => onStateChanged?.call();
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
    _channelStateSubscription = channel.stateChangeStream.listen((_) {
      onStateChanged?.call();
    });
    // Drain inbound frames but do not expose plaintext commands. The
    // authenticated ephemeral-key/AEAD protocol must be implemented first.
    _messageSubscription = channel.messageStream.listen((_) {
      // Drain and discard all application frames until the authenticated
      // ephemeral-key/AEAD protocol is established. Never parse commands here.
    });
    onStateChanged?.call();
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
    onStateChanged?.call();
  }
}
