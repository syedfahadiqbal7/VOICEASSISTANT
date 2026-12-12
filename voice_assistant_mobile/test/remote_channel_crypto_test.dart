import 'dart:convert';

import 'package:cryptography/cryptography.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/remote_channel_crypto.dart';

void main() {
  group('RemoteChannelCrypto interoperability', () {
    test('matches the Python X25519/HKDF directional-key vector', () async {
      final x25519 = X25519();
      final mobile = await x25519.newKeyPairFromSeed(
        List<int>.generate(32, (index) => index + 1),
      );
      final desktop = await x25519.newKeyPairFromSeed(
        List<int>.generate(32, (index) => index + 33),
      );
      final mobilePublic = await mobile.extractPublicKey();
      final desktopPublic = await desktop.extractPublicKey();
      final context = {
        'sessionId': 'b' * 32,
        'mobileDeviceId': 'a' * 32,
        'desktopIdentityId': 'd' * 32,
      };
      final mobileKeys = await RemoteChannelCrypto.derive(
        localKeyPair: mobile,
        remotePublicKey: desktopPublic.bytes,
        sessionId: context['sessionId']!,
        mobileDeviceId: context['mobileDeviceId']!,
        desktopIdentityId: context['desktopIdentityId']!,
      );
      final desktopKeys = await RemoteChannelCrypto.derive(
        localKeyPair: desktop,
        remotePublicKey: mobilePublic.bytes,
        sessionId: context['sessionId']!,
        mobileDeviceId: context['mobileDeviceId']!,
        desktopIdentityId: context['desktopIdentityId']!,
      );
      expect(mobileKeys.mobileToDesktop, desktopKeys.mobileToDesktop);
      expect(mobileKeys.desktopToMobile, desktopKeys.desktopToMobile);
      expect(
        mobileKeys.mobileToDesktop,
        base64Url.decode('SFU_3yt0Gczw1_uIrngae-9wPZs13B-daD-VIdiMnJM='),
      );
      expect(
        mobileKeys.desktopToMobile,
        base64Url.decode('yF94Qdl8ZeUa8ZrTeA8brl20VHxw0BXFYQ8hJAJeMqA='),
      );
      expect(mobileKeys.mobileToDesktop, isNot(mobileKeys.desktopToMobile));
    });

    test('rejects invalid key lengths and context identifiers', () async {
      final pair = await X25519().newKeyPair();
      expect(
        () => RemoteChannelCrypto.derive(
          localKeyPair: pair,
          remotePublicKey: [1, 2],
          sessionId: 'b' * 32,
          mobileDeviceId: 'a' * 32,
          desktopIdentityId: 'd' * 32,
        ),
        throwsA(isA<RemoteChannelCryptoException>()),
      );
      final publicKey = await pair.extractPublicKey();
      expect(
        () => RemoteChannelCrypto.derive(
          localKeyPair: pair,
          remotePublicKey: publicKey.bytes,
          sessionId: 'invalid',
          mobileDeviceId: 'a' * 32,
          desktopIdentityId: 'd' * 32,
        ),
        throwsA(isA<RemoteChannelCryptoException>()),
      );
    });
  });
}
