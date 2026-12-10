import 'dart:convert';

import 'package:cryptography/cryptography.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/mobile_identity_service.dart';
import 'package:voice_assistant_mobile/services/remote_channel_crypto.dart';
import 'package:voice_assistant_mobile/services/remote_channel_handshake.dart';

class _MemoryIdentityStorage implements MobileIdentitySecretStorage {
  final values = <String, String>{};
  @override
  Future<String?> read(String key) async => values[key];
  @override
  Future<void> write(String key, String value) async {
    values[key] = value;
  }
}

const _clientDomain = 'VOICEASSISTANT-REMOTE-CHANNEL-CLIENT-HELLO-v1\u0000';
const _serverDomain = 'VOICEASSISTANT-REMOTE-CHANNEL-SERVER-HELLO-v1\u0000';

String _canonical(Map<String, dynamic> value) {
  final keys = value.keys.toList()..sort();
  return jsonEncode({for (final key in keys) key: value[key]});
}

String _b64(List<int> value) => base64Url.encode(value).replaceAll('=', '');

List<int> _decode(String value) =>
    base64Url.decode(value.padRight(value.length + ((4 - value.length % 4) % 4), '='));

Future<Map<String, dynamic>> _serverHello({
  required Map<String, dynamic> clientHello,
  required KeyPair desktopEphemeral,
  required KeyPair desktopIdentity,
}) async {
  final ephemeralPublic = await desktopEphemeral.extractPublicKey() as SimplePublicKey;
  final unsigned = <String, dynamic>{
    'protocol_version': 1,
    'message_type': 'server_hello',
    'session_id': clientHello['session_id'],
    'mobile_device_id': clientHello['mobile_device_id'],
    'desktop_identity_id': clientHello['desktop_identity_id'],
    'handshake_id': clientHello['handshake_id'],
    'issued_at_ms': clientHello['issued_at_ms'],
    'mobile_ephemeral_public_key': clientHello['mobile_ephemeral_public_key'],
    'desktop_ephemeral_public_key': _b64(ephemeralPublic.bytes),
    'mobile_signature': clientHello['signature'],
  };
  final signature = await Ed25519().sign(
    [
      ...utf8.encode(_serverDomain),
      ...utf8.encode(_canonical(unsigned)),
    ],
    keyPair: desktopIdentity,
  );
  return {...unsigned, 'signature': _b64(signature.bytes)};
}

void main() {
  group('MobileRemoteChannelHandshake', () {
    test('signs client hello and accepts a pinned desktop transcript', () async {
      final identity = MobileIdentityService(storage: _MemoryIdentityStorage());
      await identity.loadOrCreateForPairing();
      final desktopIdentity = await Ed25519().newKeyPair();
      final desktopPublic = await desktopIdentity.extractPublicKey() as SimplePublicKey;
      final desktopEphemeral = await X25519().newKeyPair();
      final now = DateTime.now().toUtc().millisecondsSinceEpoch;
      final handshake = MobileRemoteChannelHandshake(
        identity: identity,
        sessionId: 'b' * 32,
        mobileDeviceId: 'a' * 32,
        desktopIdentityId: 'd' * 32,
        desktopPublicKey: _b64(desktopPublic.bytes),
        nowMs: now,
        handshakeId: 'c' * 32,
      );
      final hello = await handshake.createClientHello();
      expect(hello['message_type'], 'client_hello');
      final mobileIdentity = await identity.load();
      expect(mobileIdentity, isNotNull);
      expect(
        await MobileIdentityService.verify(
          publicKey: mobileIdentity!.publicKey,
          message: [
            ...utf8.encode(_clientDomain),
            ...utf8.encode(_canonical({
              for (final entry in hello.entries)
                if (entry.key != 'signature') entry.key: entry.value,
            })),
          ],
          signature: _decode(hello['signature'] as String),
        ),
        isTrue,
      );
      final response = await _serverHello(
        clientHello: hello,
        desktopEphemeral: desktopEphemeral,
        desktopIdentity: desktopIdentity,
      );
      final mobileKeys = await handshake.acceptServerHello(response);
      final desktopKeys = await RemoteChannelCrypto.derive(
        localKeyPair: desktopEphemeral,
        remotePublicKey: _decode(hello['mobile_ephemeral_public_key'] as String),
        sessionId: 'b' * 32,
        mobileDeviceId: 'a' * 32,
        desktopIdentityId: 'd' * 32,
      );
      expect(mobileKeys.mobileToDesktop, desktopKeys.mobileToDesktop);
      expect(mobileKeys.desktopToMobile, desktopKeys.desktopToMobile);
      await expectLater(
        handshake.acceptServerHello(response),
        throwsA(isA<StateError>()),
      );
    });

    test('rejects an altered or incorrectly signed desktop transcript', () async {
      final identity = MobileIdentityService(storage: _MemoryIdentityStorage());
      await identity.loadOrCreateForPairing();
      final desktopIdentity = await Ed25519().newKeyPair();
      final desktopPublic = await desktopIdentity.extractPublicKey() as SimplePublicKey;
      final handshake = MobileRemoteChannelHandshake(
        identity: identity,
        sessionId: 'b' * 32,
        mobileDeviceId: 'a' * 32,
        desktopIdentityId: 'd' * 32,
        desktopPublicKey: _b64(desktopPublic.bytes),
        handshakeId: 'c' * 32,
      );
      final hello = await handshake.createClientHello();
      final response = await _serverHello(
        clientHello: hello,
        desktopEphemeral: await X25519().newKeyPair(),
        desktopIdentity: desktopIdentity,
      );
      final tampered = Map<String, dynamic>.from(response)
        ..['desktop_identity_id'] = 'e' * 32;
      await expectLater(
        handshake.acceptServerHello(tampered),
        throwsA(isA<FormatException>()),
      );
    });
  });
}
