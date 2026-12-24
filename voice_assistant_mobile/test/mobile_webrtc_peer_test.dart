import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/mobile_webrtc_peer.dart';

void main() {
  group('MobileWebRtcPeer ICE candidate validation', () {
    test('accepts a bounded candidate with optional media identifiers', () {
      final candidate = MobileWebRtcPeer.parseRemoteIceCandidate({
        'candidate': 'candidate:1 1 udp 2122260223 192.0.2.10 50000 typ host',
        'sdp_mid': '0',
        'sdp_m_line_index': 0,
      });
      expect(candidate.candidate, startsWith('candidate:1'));
      expect(candidate.sdpMid, '0');
      expect(candidate.sdpMLineIndex, 0);
    });

    test('accepts nullable media identifiers', () {
      final candidate = MobileWebRtcPeer.parseRemoteIceCandidate({
        'candidate': 'candidate:2 1 udp 1 192.0.2.11 50001 typ host',
        'sdp_mid': null,
        'sdp_m_line_index': null,
      });
      expect(candidate.sdpMid, isNull);
      expect(candidate.sdpMLineIndex, isNull);
    });

    test('rejects missing, oversized, mistyped and extra candidate fields', () {
      expect(
        () => MobileWebRtcPeer.parseRemoteIceCandidate({'candidate': ''}),
        throwsFormatException,
      );
      expect(
        () => MobileWebRtcPeer.parseRemoteIceCandidate({
          'candidate': List<String>.filled(4097, 'x').join(),
          'sdp_mid': null,
          'sdp_m_line_index': null,
        }),
        throwsFormatException,
      );
      expect(
        () => MobileWebRtcPeer.parseRemoteIceCandidate({
          'candidate': 'candidate:1',
          'sdp_mid': 7,
          'sdp_m_line_index': null,
        }),
        throwsFormatException,
      );
      expect(
        () => MobileWebRtcPeer.parseRemoteIceCandidate({
          'candidate': 'candidate:1',
          'sdp_mid': null,
          'sdp_m_line_index': -1,
        }),
        throwsFormatException,
      );
      expect(
        () => MobileWebRtcPeer.parseRemoteIceCandidate({
          'candidate': 'candidate:1',
          'sdp_mid': null,
          'sdp_m_line_index': null,
          'unexpected': true,
        }),
        throwsFormatException,
      );
    });
  });
}
