import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/mobile_webrtc_session.dart';
import 'package:voice_assistant_mobile/services/mobile_relay_client.dart';

void main() {
  group('Mobile WebRTC ICE configuration', () {
    test('accepts STUN and TURN entries with expiring credentials', () {
      final config = MobileWebRtcSession.validateIceServers(
        [
        {'urls': ['stun:stun.example.net:3478']},
        {
          'urls': ['turn:turn.example.net:3478', 'turns:turn.example.net:5349'],
          'username': 'expiry:device',
          'credential': 'short-lived',
        },
        ],
        expectedMobileId: 'c' * 32,
      );
      expect(config, hasLength(2));
      expect(config.last['username'], 'expiry:device');
    });

    test('rejects TURN entries without credentials', () {
      expect(
        () => MobileWebRtcSession.validateIceServers(
          [
          {'urls': 'turn:turn.example.net:3478'},
          ],
          expectedMobileId: 'c' * 32,
        ),
        throwsA(isA<MobileRelayException>()),
      );
    });

    test('rejects unsupported schemes and credentialed STUN entries', () {
      expect(
        () => MobileWebRtcSession.validateIceServers([
          {'urls': 'https://stun.example.net'},
        ]),
        throwsA(isA<MobileRelayException>()),
      );
      expect(
        () => MobileWebRtcSession.validateIceServers([
          {
            'urls': 'stun:stun.example.net',
            'username': 'not-allowed',
            'credential': 'not-allowed',
          },
        ]),
        throwsA(isA<MobileRelayException>()),
      );
    });

    test('rejects unbounded or malformed ICE server lists', () {
      expect(
        () => MobileWebRtcSession.validateIceServers(
          List.filled(9, {'urls': 'stun:stun.example.net'}),
          expectedMobileId: 'c' * 32,
        ),
        throwsA(isA<MobileRelayException>()),
      );
      expect(
        () => MobileWebRtcSession.validateIceServers([
          {'urls': ['stun:stun.example.net', 42]},
        ]),
        throwsA(isA<MobileRelayException>()),
      );
    });
  });
}
