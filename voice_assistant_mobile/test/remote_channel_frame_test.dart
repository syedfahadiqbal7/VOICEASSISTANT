import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/remote_channel_frame.dart';

void main() {
  group('RemoteChannelFrameCodec', () {
    final key = List<int>.generate(32, (index) => index);

    test('matches the Python AES-256-GCM framing vector', () async {
      final encoder = RemoteChannelFrameCodec(key: key, direction: 0);
      final frame = await encoder.encode('{"type":"ping"}'.codeUnits);
      expect(
        frame,
        [
          1, 0, 0, 0, 0, 0, 0, 0, 0, 1,
          157, 121, 89, 252, 23, 238, 77, 114, 196, 75, 124, 169, 118,
          13, 23, 182, 158, 75, 123, 244, 163, 44, 41, 3, 142, 255, 121,
          29, 139, 248, 115,
        ],
      );
      final decoder = RemoteChannelFrameCodec(key: key, direction: 0);
      final decoded = await decoder.decode(frame);
      expect(decoded.direction, 0);
      expect(decoded.sequence, 1);
      expect(String.fromCharCodes(decoded.plaintext), '{"type":"ping"}');
    });

    test('rejects tampering without advancing replay state', () async {
      final encoder = RemoteChannelFrameCodec(key: key, direction: 0);
      final first = await encoder.encode('first'.codeUnits);
      final second = await encoder.encode('second'.codeUnits);
      final receiver = RemoteChannelFrameCodec(key: key, direction: 0);
      final tampered = List<int>.from(first);
      tampered[first.length - 1] = tampered[first.length - 1] ^ 1;
      await expectLater(
        receiver.decode(tampered),
        throwsA(isA<RemoteChannelFrameException>()),
      );
      expect(
        String.fromCharCodes((await receiver.decode(first)).plaintext),
        'first',
      );
      expect(
        String.fromCharCodes((await receiver.decode(second)).plaintext),
        'second',
      );
    });

    test('rejects replay, wrong direction, and truncated frames', () async {
      final sender = RemoteChannelFrameCodec(key: key, direction: 0);
      final frame = await sender.encode('hello'.codeUnits);
      final receiver = RemoteChannelFrameCodec(key: key, direction: 0);
      await receiver.decode(frame);
      await expectLater(
        receiver.decode(frame),
        throwsA(isA<RemoteChannelFrameException>()),
      );
      await expectLater(
        RemoteChannelFrameCodec(key: key, direction: 1).decode(frame),
        throwsA(isA<RemoteChannelFrameException>()),
      );
      await expectLater(
        receiver.decode([1, 2, 3]),
        throwsA(isA<RemoteChannelFrameException>()),
      );
    });

    test('enforces key, direction, and payload limits', () async {
      expect(
        () => RemoteChannelFrameCodec(key: [1], direction: 0),
        throwsA(isA<RemoteChannelFrameException>()),
      );
      expect(
        () => RemoteChannelFrameCodec(key: key, direction: 2),
        throwsA(isA<RemoteChannelFrameException>()),
      );
      final codec = RemoteChannelFrameCodec(
        key: key,
        direction: 0,
        maxPlaintextBytes: 4,
      );
      await expectLater(
        codec.encode([]),
        throwsA(isA<RemoteChannelFrameException>()),
      );
      await expectLater(
        codec.encode('12345'.codeUnits),
        throwsA(isA<RemoteChannelFrameException>()),
      );
    });
  });
}
