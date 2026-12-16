import 'dart:async';

/// Provides bounded recovery time for transient WebRTC disconnections.
class RemoteDisconnectRecovery {
  RemoteDisconnectRecovery({
    required this.gracePeriod,
    required this.onExpired,
  }) {
    if (gracePeriod <= Duration.zero) {
      throw ArgumentError.value(gracePeriod, 'gracePeriod', 'Must be positive');
    }
  }

  final Duration gracePeriod;
  final void Function() onExpired;

  Timer? _timer;
  bool _disposed = false;

  bool get isPending => _timer?.isActive ?? false;
  bool get isDisposed => _disposed;

  /// Starts one grace timer. Repeated disconnect notifications do not extend it.
  void onDisconnected() {
    if (_disposed || isPending) return;
    _timer = Timer(gracePeriod, () {
      _timer = null;
      if (!_disposed) onExpired();
    });
  }

  /// Cancels the grace timer after the peer has recovered.
  void onConnected() {
    if (_disposed) return;
    _timer?.cancel();
    _timer = null;
  }

  /// Permanently disables this guard and cancels any pending callback.
  void dispose() {
    if (_disposed) return;
    _disposed = true;
    _timer?.cancel();
    _timer = null;
  }
}
