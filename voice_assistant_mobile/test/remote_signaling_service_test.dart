import 'dart:convert';

import 'package:cryptography/cryptography.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/remote_signaling_service.dart';
import 'package:voice_assistant_mobile/services/signaling_envelope.dart';

void main() {
  const senderId = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
  const recipientId = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';
  const sessionId = 'cccccccccccccccccccccccccccccccc';
  const now = 1800000000000;

  late Ed25519 algorithm;
  late SimpleKeyPair keyPair;
  late String publicKey;
  late Map<String, dynamic> envelope;

  setUp(() async {
    algorithm = Ed25519();
    keyPair = await algorithm.newKeyPair();
    publicKey = base64Url.encode((await keyPair.extractPublicKey()).bytes)
        .replaceAll('=', '');
    final unsigned = <String, dynamic>{
      'protocol_version': 1,
      'sender_id': senderId,
      'recipient_id': recipientId,
      'session_id': sessionId,
      'message_id': 'dddddddddddddddddddddddddddddddd',
      'sequence': 1,
      'issued_at_ms': now,
      'expires_at_ms': now + 30000,
      'message_type': 'sdp.offer',
      'payload': {'sdp': 'v=0\\r\\n', 'type': 'offer'},
    };
    final signature = await algorithm.sign(
      canonicalSignalingBytes(unsigned),
      keyPair: keyPair,
    );
    envelope = {
      ...unsigned,
      'signature': base64Url.encode(signature.bytes).replaceAll('=', ''),
    };
  });

  tearDown(() async {
    keyPair.destroy();
  });

  Future<Map<String, dynamic>> verify({
    Map<String, dynamic>? candidate,
    String expectedSender = senderId,
    String expectedRecipient = recipientId,
    String expectedSession = sessionId,
    int previousSequence = 0,
    int timestamp = now,
  }) {
    return RemoteSignalingService.verifyDesktopEnvelope(
      candidate ?? envelope,
      expectedSenderId: expectedSender,
      expectedRecipientId: expectedRecipient,
      expectedSessionId: expectedSession,
      publicKey: publicKey,
      previousSequence: previousSequence,
      nowMs: timestamp,
    );
  }

  test('accepts a valid signed desktop SDP offer', () async {
    final result = await verify();
    expect(result['message_type'], 'sdp.offer');
    expect(result['sequence'], 1);
  });

  test('rejects a different sender, recipient, or session', () async {
    await expectLater(
      verify(expectedSender: 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'),
      throwsFormatException,
    );
    await expectLater(
      verify(expectedRecipient: 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'),
      throwsFormatException,
    );
    await expectLater(
      verify(expectedSession: 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'),
      throwsFormatException,
    );
  });

  test('rejects expired, future, and overlong envelopes', () async {
    await expectLater(verify(timestamp: now + 30000), throwsFormatException);
    await expectLater(verify(timestamp: now - 10001), throwsFormatException);
    final overlong = Map<String, dynamic>.from(envelope)
      ..['expires_at_ms'] = now + 60001;
    await expectLater(verify(candidate: overlong), throwsFormatException);
  });

  test('rejects replayed or out-of-order sequence numbers', () async {
    await expectLater(verify(previousSequence: 1), throwsFormatException);
  });

  test('rejects unsupported signaling message types', () async {
    final unsupported = Map<String, dynamic>.from(envelope)
      ..['message_type'] = 'command.execute';
    await expectLater(verify(candidate: unsupported), throwsFormatException);
  });

  test('rejects modified payload and non-canonical signature', () async {
    final modified = Map<String, dynamic>.from(envelope)
      ..['payload'] = {'sdp': 'tampered'};
    await expectLater(verify(candidate: modified), throwsFormatException);
    final malformed = Map<String, dynamic>.from(envelope)
      ..['signature'] = '${envelope['signature']}=';
    await expectLater(verify(candidate: malformed), throwsFormatException);
  });
}
