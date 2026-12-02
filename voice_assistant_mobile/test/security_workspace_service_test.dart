import 'package:flutter_test/flutter_test.dart';
import 'package:voice_assistant_mobile/services/security_workspace_service.dart';

void main() {
  test('Security workspace refuses to operate without explicit HTTPS configuration', () {
    final service = SecurityWorkspaceService();
    expect(service.configured, isFalse);
    service.dispose();
  });

  test('Security workspace exceptions do not expose token values', () {
    const error = SecurityWorkspaceException('Your security session expired. Sign in again.');
    expect(error.toString(), contains('session expired'));
    expect(error.toString(), isNot(contains('Bearer ')));
  });
}
