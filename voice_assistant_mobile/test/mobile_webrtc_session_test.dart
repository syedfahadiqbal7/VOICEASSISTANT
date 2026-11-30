import 'dart:core' as core;

import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/mobile_webrtc_session.dart';
import 'package:voice_assistant_mobile/services/mobile_relay_client.dart';

void main() {
  const mobileId = 'cccccccccccccccccccccccccccccccc';

  group('Mobile WebRTC ICE configuration', () {
    test('accepts STUN and per-device expiring TURN credentials', () {
      final expiry = core.DateTime.now().millisecondsSinceEpoch ~/ 1000 + 3600;
      final username = '$expiry:$mobileId';
      final config = MobileWebRtcSession.validateIceServers(
        [
          {'urls': ['stun:stun.example.net:3478']},
          {
            'urls': ['turn:turn.example.net:3478', 'turns:turn.example.net:5349'],
            'username': username,
            'credential': 'short-lived',
          },
        ],
        expectedMobileId: mobileId,
      );
      expect(config, hasLength(2));
      expect(config.last['username'], username);
    });

    test('rejects TURN entries without credentials', () {
      expect(
        () => MobileWebRtcSession.validateIceServers(
          [{'urls': 'turn:turn.example.net:3478'}],
          expectedMobileId: mobileId,
        ),
        throwsA(isA<MobileRelayException>()),
      );
    });

    test('rejects static or mismatched TURN credentials', () {
      expect(
        () => MobileWebRtcSession.validateIceServers(
          [{
            'urls': 'turn:turn.example.net:3478',
            'username': 'static-user',
            'credential': 'static-password',
          }],
          expectedMobileId: mobileId,
        ),
        throwsA(isA<MobileRelayException>()),
      );
      final expiry = core.DateTime.now().millisecondsSinceEpoch ~/ 1000 + 3600;
      expect(
        () => MobileWebRtcSession.validateIceServers(
          [{
            'urls': 'turn:turn.example.net:3478',
            'username': '$expiry:dddddddddddddddddddddddddddddddd',
            'credential': 'short-lived',
          }],
          expectedMobileId: mobileId,
        ),
        throwsA(isA<MobileRelayException>()),
      );
    });

    test('rejects unsupported schemes and credentialed STUN entries', () {
      expect(
        () => MobileWebRtcSession.validateIceServers(
          [{'urls': 'https://stun.example.net'}],
          expectedMobileId: mobileId,
        ),
        throwsA(isA<MobileRelayException>()),
      );
      expect(
        () => MobileWebRtcSession.validateIceServers(
          [{
            'urls': 'stun:stun.example.net',
            'username': 'not-allowed',
            'credential': 'not-allowed',
          }],
          expectedMobileId: mobileId,
        ),
        throwsA(isA<MobileRelayException>()),
      );
    });

    test('rejects unbounded or malformed ICE server lists', () {
      expect(
        () => MobileWebRtcSession.validateIceServers(
          core.List.filled(9, {'urls': 'stun:stun.example.net'}),
          expectedMobileId: mobileId,
        ),
        throwsA(isA<MobileRelayException>()),
      );
      expect(
        () => MobileWebRtcSession.validateIceServers(
          [{'urls': ['stun:stun.example.net', 42]}],
          expectedMobileId: mobileId,
        ),
        throwsA(isA<MobileRelayException>()),
      );
    });
  });

  group('Mobile WebRTC remote command envelope', () {
    test('encodes allowlisted commands', () {
      final encoded = MobileWebRtcSession.encodeRemoteCommand({
        'type': 'user_message',
        'text': 'hello',
      });
      expect(encoded, contains('"type":"remote.command"'));
      expect(encoded, contains('"user_message"'));
    });

    test('rejects unsupported command types', () {
      expect(
        () => MobileWebRtcSession.encodeRemoteCommand({'type': 'shell'}),
        throwsA(isA<MobileRelayException>()),
      );
    });

    test('rejects oversized command envelopes', () {
      expect(
        () => MobileWebRtcSession.encodeRemoteCommand({
          'type': 'user_message',
          'text': core.List<core.String>.filled(5000, 'x').join(),
        }),
        throwsA(isA<MobileRelayException>()),
      );
    });
  });
}
