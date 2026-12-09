import 'dart:convert';

import 'package:cryptography/cryptography.dart';

const int remoteChannelProtocolVersion = 1;
const String _domainSalt = 'VOICEASSISTANT-REMOTE-CHANNEL-v1';
const String _hkdfInfo = 'VOICEASSISTANT-REMOTE-CHANNEL-KEYS-v1';
final RegExp _remoteIdPattern = RegExp(r'^[0-9a-f]{32}$');

class RemoteChannelCryptoException implements Exception {
  const RemoteChannelCryptoException(this.message);
  final String message;
  @override
  String toString() => message;
}

class RemoteChannelEphemeralKeyPair {
  const RemoteChannelEphemeralKeyPair({
    required this.keyPair,
    required this.publicKey,
  });
  final KeyPair keyPair;
  final List<int> publicKey;
}

class RemoteChannelKeys {
  const RemoteChannelKeys({
    required this.mobileToDesktop,
    required this.desktopToMobile,
  });
  final List<int> mobileToDesktop;
  final List<int> desktopToMobile;
}

/// Primitive-only X25519/HKDF key schedule. This does not authenticate peers.
/// Callers must verify signatures over the complete handshake transcript
/// against the already-pinned Ed25519 identities before using either key.
class RemoteChannelCrypto {
  static final X25519 _x25519 = X25519();

  static Future<RemoteChannelEphemeralKeyPair> generateEphemeralKeyPair() async {
    final pair = await _x25519.newKeyPair();
    final publicKey = await pair.extractPublicKey();
    if (publicKey.bytes.length != 32) {
      throw const RemoteChannelCryptoException('Generated X25519 public key has invalid length');
    }
    return RemoteChannelEphemeralKeyPair(
      keyPair: pair,
      publicKey: List<int>.unmodifiable(publicKey.bytes),
    );
  }

  static Future<RemoteChannelKeys> derive({
    required KeyPair localKeyPair,
    required List<int> remotePublicKey,
    required String sessionId,
    required String mobileDeviceId,
    required String desktopIdentityId,
  }) async {
    if (remotePublicKey.length != 32) {
      throw const RemoteChannelCryptoException('X25519 public key must be exactly 32 bytes');
    }
    for (final value in [sessionId, mobileDeviceId, desktopIdentityId]) {
      if (!_remoteIdPattern.hasMatch(value)) {
        throw const RemoteChannelCryptoException('Remote-channel context identifiers are invalid');
      }
    }

    // Keep this key order and compact JSON encoding byte-for-byte aligned
    // with mobile_api/remote_channel_crypto.py.
    final context = utf8.encode(jsonEncode({
      'desktop_identity_id': desktopIdentityId,
      'mobile_device_id': mobileDeviceId,
      'protocol_version': remoteChannelProtocolVersion,
      'session_id': sessionId,
    }));
    final salt = await Sha256().hash([
      ...utf8.encode(_domainSalt),
      0,
      ...context,
    ]);
    final remote = SimplePublicKey(
      List<int>.unmodifiable(remotePublicKey),
      type: KeyPairType.x25519,
    );
    final sharedSecret = await _x25519.sharedSecretKey(
      keyPair: localKeyPair,
      remotePublicKey: remote,
    );
    final material = await Hkdf(
      hmac: Hmac.sha256(),
      outputLength: 64,
    ).deriveKey(
      secretKey: sharedSecret,
      nonce: salt.bytes,
      info: utf8.encode(_hkdfInfo),
    );
    final bytes = await material.extractBytes();
    if (bytes.length != 64) {
      throw const RemoteChannelCryptoException('HKDF returned invalid key material');
    }
    return RemoteChannelKeys(
      mobileToDesktop: List<int>.unmodifiable(bytes.sublist(0, 32)),
      desktopToMobile: List<int>.unmodifiable(bytes.sublist(32, 64)),
    );
  }
}
