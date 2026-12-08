import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/ice_server_configuration.dart';

void main() {
  final now = DateTime.utc(2026, 12, 8, 10);
  Map<String, dynamic> payload({int ttl = 300, int? expiry, List<dynamic>? servers}) {
    final expiresAtMs = expiry ?? now.add(Duration(seconds: ttl)).millisecondsSinceEpoch;
    return {
      'ice_servers': servers ?? [
        {'urls': ['stun:stun.example.com:3478']},
        {
          'urls': ['turn:turn.example.com:3478?transport=udp', 'turns:turn.example.com:5349?transport=tcp'],
          'username': '${expiresAtMs ~/ 1000}:0123456789abcdef0123456789abcdef',
          'credential': 'AAAAAAAAAAAAAAAAAAAAAAAAAAA=',
          'credentialType': 'password',
        },
      ],
      'expires_at_ms': expiresAtMs,
      'credential_ttl_seconds': ttl,
    };
  }

  group('IceServerConfiguration', () {
    test('parses STUN and authenticated TURN entries', () {
      final config = IceServerConfiguration.fromJson(payload(), now: now);
      expect(config.iceServers, hasLength(2));
      expect(config.iceServers.first['urls'], ['stun:stun.example.com:3478']);
      expect(config.iceServers.last['username'], endsWith(':0123456789abcdef0123456789abcdef'));
      expect(config.iceServers.last['credentialType'], 'password');
      expect(config.credentialTtlSeconds, 300);\n      expect(IceServerConfiguration.fromJson(payload(), now: now, expectedDeviceId: '0123456789abcdef0123456789abcdef').iceServers, hasLength(2));
      expect(() => IceServerConfiguration.fromJson(payload(), now: now, expectedDeviceId: 'ffffffffffffffffffffffffffffffff'), throwsFormatException);
    });
    test('rejects expired credentials', () {
      expect(() => IceServerConfiguration.fromJson(payload(expiry: now.millisecondsSinceEpoch), now: now), throwsFormatException);
    });
    test('rejects excessive lifetime and unsupported response fields', () {
      expect(() => IceServerConfiguration.fromJson(payload(expiry: now.add(const Duration(minutes: 10)).millisecondsSinceEpoch), now: now), throwsFormatException);
      final extra = payload()..['unexpected'] = true;
      expect(() => IceServerConfiguration.fromJson(extra, now: now), throwsFormatException);
    });
    test('rejects malformed URLs and embedded credentials', () {
      for (final url in ['http://turn.example.com:3478', 'turn:user@turn.example.com:3478', 'turn:turn.example.com:3478?transport=udp&admin=true', 'stun:turn.example.com:3478?transport=udp', 'turn:turn.example.com:70000', 'turn:turn.example.com:3478?transport=udp&transport=tcp']) {
        expect(() => IceServerConfiguration.fromJson(payload(servers: [{'urls': [url]}]), now: now), throwsFormatException, reason: url);
      }
    });
    test('requires credentials for TURN and rejects credentials on STUN', () {
      expect(() => IceServerConfiguration.fromJson(payload(servers: [{'urls': ['turn:turn.example.com:3478']}]), now: now), throwsFormatException);
      expect(() => IceServerConfiguration.fromJson(payload(servers: [{'urls': ['stun:stun.example.com:3478'], 'username': 'unexpected'}]), now: now), throwsFormatException);
    });
    test('rejects non-HTTPS endpoint before making a request', () async {
      await expectLater(IceServerConfiguration.fetch(desktopEndpoint: Uri.parse('http://desktop.example.com'), sessionId: 'session', accessTicket: 'ticket', deviceId: 'device'), throwsFormatException);
    });
  });
}