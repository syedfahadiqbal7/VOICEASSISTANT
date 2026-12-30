import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/remote_disconnect_recovery.dart';

void main() {
  group('RemoteDisconnectRecovery', () {
    test('cancels the grace timer when the connection recovers', () async {
      var expired = false;
      final recovery = RemoteDisconnectRecovery(
        gracePeriod: const Duration(milliseconds: 40),
        onExpired: () => expired = true,
      );

      recovery.onDisconnected();
      expect(recovery.isPending, isTrue);
      await Future<void>.delayed(const Duration(milliseconds: 10));
      recovery.onConnected();
      await Future<void>.delayed(const Duration(milliseconds: 50));

      expect(expired, isFalse);
      expect(recovery.isPending, isFalse);
      recovery.dispose();
    });

    test('expires once when the connection does not recover', () async {
      var expirations = 0;
      final recovery = RemoteDisconnectRecovery(
        gracePeriod: const Duration(milliseconds: 25),
        onExpired: () => expirations++,
      );

      recovery.onDisconnected();
      recovery.onDisconnected();
      await Future<void>.delayed(const Duration(milliseconds: 40));

      expect(expirations, 1);
      expect(recovery.isPending, isFalse);
      recovery.dispose();
    });

    test('starts a fresh grace window after a successful recovery', () async {
      var expirations = 0;
      final recovery = RemoteDisconnectRecovery(
        gracePeriod: const Duration(milliseconds: 35),
        onExpired: () => expirations++,
      );

      recovery.onDisconnected();
      await Future<void>.delayed(const Duration(milliseconds: 10));
      recovery.onConnected();
      await Future<void>.delayed(const Duration(milliseconds: 35));
      expect(expirations, 0);

      recovery.onDisconnected();
      await Future<void>.delayed(const Duration(milliseconds: 45));
      expect(expirations, 1);
      recovery.dispose();
    });

    test('dispose cancels a pending callback permanently', () async {
      var expirations = 0;
      final recovery = RemoteDisconnectRecovery(
        gracePeriod: const Duration(milliseconds: 25),
        onExpired: () => expirations++,
      );

      recovery.onDisconnected();
      recovery.dispose();
      recovery.dispose();
      await Future<void>.delayed(const Duration(milliseconds: 40));
      recovery.onDisconnected();

      expect(expirations, 0);
      expect(recovery.isDisposed, isTrue);
      expect(recovery.isPending, isFalse);
    });

    test('rejects a non-positive grace period', () {
      expect(
        () => RemoteDisconnectRecovery(
          gracePeriod: Duration.zero,
          onExpired: () {},
        ),
        throwsArgumentError,
      );
    });
  });
}
