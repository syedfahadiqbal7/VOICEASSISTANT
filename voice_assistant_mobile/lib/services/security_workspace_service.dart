import 'dart:convert';

import 'package:flutter_appauth/flutter_appauth.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:http/http.dart' as http;

const _issuer = String.fromEnvironment('SECURITY_OIDC_ISSUER');
const _clientId = String.fromEnvironment('SECURITY_OIDC_CLIENT_ID');
const _redirectUri = String.fromEnvironment(
  'SECURITY_OIDC_REDIRECT_URI',
  defaultValue: 'com.voiceassistant.mobile:/oauth2redirect',
);
const _apiBase = String.fromEnvironment('SECURITY_API_BASE_URL');

class SecurityWorkspaceException implements Exception {
  const SecurityWorkspaceException(this.message);
  final String message;
  @override
  String toString() => message;
}

/// Keycloak Authorization Code + PKCE client. Tokens are stored only in
/// platform secure storage and never logged or placed in URLs.
class SecurityWorkspaceService {
  SecurityWorkspaceService({http.Client? client})
      : _client = client ?? http.Client();

  static const FlutterAppAuth _appAuth = FlutterAppAuth();
  static const FlutterSecureStorage _storage = FlutterSecureStorage(
    aOptions: AndroidOptions(encryptedSharedPreferences: true),
    iOptions: IOSOptions(
      accessibility: KeychainAccessibility.first_unlock_this_device,
      synchronizable: false,
    ),
  );

  final http.Client _client;

  bool get configured {
    final issuer = Uri.tryParse(_issuer);
    final api = Uri.tryParse(_apiBase);
    return issuer != null &&
        issuer.scheme == 'https' &&
        issuer.host.isNotEmpty &&
        issuer.userInfo.isEmpty &&
        _clientId.trim().isNotEmpty &&
        api != null &&
        api.scheme == 'https' &&
        api.host.isNotEmpty &&
        api.userInfo.isEmpty;
  }

  Future<bool> get isSignedIn async {
    final token = await _storage.read(key: 'security_access_token');
    final expiry = int.tryParse(
          await _storage.read(key: 'security_access_expiry_ms') ?? '',
        ) ??
        0;
    return token != null &&
        token.isNotEmpty &&
        expiry > DateTime.now().millisecondsSinceEpoch + 30000;
  }

  /// Restore a secure session, refreshing the access token when needed.
  Future<bool> restoreSession() async {
    final token = await _storage.read(key: 'security_access_token');
    final refresh = await _storage.read(key: 'security_refresh_token');
    if ((token == null || token.isEmpty) && (refresh == null || refresh.isEmpty)) {
      return false;
    }
    try {
      await _accessToken();
      return true;
    } on SecurityWorkspaceException {
      return false;
    }
  }

  Future<void> signIn() async {
    if (!configured) {
      throw const SecurityWorkspaceException(
        'Security login is not configured. Set SECURITY_OIDC_ISSUER, '
        'SECURITY_OIDC_CLIENT_ID and SECURITY_API_BASE_URL at build time.',
      );
    }
    final result = await _appAuth.authorizeAndExchangeCode(
      AuthorizationTokenRequest(
        _clientId,
        _redirectUri,
        discoveryUrl: '${_issuer.replaceFirst(RegExp(r'/+$'), '')}/.well-known/openid-configuration',
        scopes: const ['openid', 'profile', 'email'],
        promptValues: const ['login'],
      ),
    );
    final token = result.accessToken;
    final expires = result.accessTokenExpirationDateTime;
    if (token == null || token.isEmpty || expires == null) {
      throw const SecurityWorkspaceException(
        'Keycloak did not return a usable access token.',
      );
    }
    await _storage.write(key: 'security_access_token', value: token);
    await _storage.write(
      key: 'security_access_expiry_ms',
      value: expires.millisecondsSinceEpoch.toString(),
    );
    final refreshToken = result.refreshToken;
    if (refreshToken != null) {
      await _storage.write(key: 'security_refresh_token', value: refreshToken);
    }
    final idToken = result.idToken;
    if (idToken != null) {
      await _storage.write(key: 'security_id_token', value: idToken);
    }
  }

  Future<void> signOut() async {
    // Local sign-out is intentionally explicit; the server never receives a
    // token in a URL. Keycloak SSO logout may also be performed by the browser.
    await _storage.delete(key: 'security_access_token');
    await _storage.delete(key: 'security_access_expiry_ms');
    await _storage.delete(key: 'security_refresh_token');
    await _storage.delete(key: 'security_id_token');
  }

  Future<String> _accessToken() async {
    var token = await _storage.read(key: 'security_access_token');
    var expiry = int.tryParse(
          await _storage.read(key: 'security_access_expiry_ms') ?? '',
        ) ??
        0;
    if (token != null &&
        token.isNotEmpty &&
        expiry > DateTime.now().millisecondsSinceEpoch + 30000) {
      return token;
    }
    final refresh = await _storage.read(key: 'security_refresh_token');
    if (refresh == null || refresh.isEmpty || !configured) {
      await signOut();
      throw const SecurityWorkspaceException('Your security session expired. Sign in again.');
    }
    try {
      final result = await _appAuth.token(
        TokenRequest(
          _clientId,
          _redirectUri,
          discoveryUrl: '${_issuer.replaceFirst(RegExp(r'/+$'), '')}/.well-known/openid-configuration',
          refreshToken: refresh,
          scopes: const ['openid', 'profile', 'email'],
        ),
      );
      token = result.accessToken;
      final expiresAt = result.accessTokenExpirationDateTime;
      if (token == null || expiresAt == null) {
        throw const SecurityWorkspaceException('Keycloak refresh response was incomplete.');
      }
      await _storage.write(key: 'security_access_token', value: token);
      await _storage.write(
        key: 'security_access_expiry_ms',
        value: expiresAt.millisecondsSinceEpoch.toString(),
      );
      final rotatedRefreshToken = result.refreshToken;
      if (rotatedRefreshToken != null) {
        await _storage.write(key: 'security_refresh_token', value: rotatedRefreshToken);
      }
      return token;
    } catch (_) {
      await signOut();
      throw const SecurityWorkspaceException('Your security session expired. Sign in again.');
    }
  }

  Future<dynamic> _request(
    String method,
    String path, {
    Map<String, dynamic>? body,
    Map<String, String>? query,
  }) async {
    // Do this before reading or attaching a stored bearer token. A previously
    // valid session must never bypass the HTTPS requirement after a config
    // change (for example, an HTTP API URL in a release flavor).
    if (!configured) {
      throw const SecurityWorkspaceException(
        'Security API is not configured with trusted HTTPS endpoints.',
      );
    }
    final token = await _accessToken();
    final uri = Uri.parse('${_apiBase.replaceFirst(RegExp(r'/+$'), '')}$path')
        .replace(queryParameters: query);
    final headers = {
      'Authorization': 'Bearer $token',
      'Accept': 'application/json',
      if (body != null) 'Content-Type': 'application/json',
    };
    late http.Response response;
    try {
      switch (method) {
        case 'GET':
          response = await _client.get(uri, headers: headers).timeout(const Duration(seconds: 20));
          break;
        case 'POST':
          response = await _client.post(uri, headers: headers, body: jsonEncode(body ?? {}))
              .timeout(const Duration(seconds: 20));
          break;
        default:
          throw const SecurityWorkspaceException('Unsupported API operation.');
      }
    } catch (error) {
      if (error is SecurityWorkspaceException) rethrow;
      throw const SecurityWorkspaceException('Cannot reach the on-prem Security API over HTTPS.');
    }
    dynamic payload;
    try {
      payload = response.body.isEmpty ? <String, dynamic>{} : jsonDecode(response.body);
    } catch (_) {
      throw const SecurityWorkspaceException('Security API returned an invalid response.');
    }
    if (response.statusCode < 200 || response.statusCode >= 300) {
      final detail = payload is Map ? payload['detail'] : null;
      if (response.statusCode == 401) {
        await signOut();
      }
      throw SecurityWorkspaceException(
        detail is String ? detail : 'Security API request failed (${response.statusCode}).',
      );
    }
    return payload;
  }

  Future<Map<String, dynamic>> me() async =>
      Map<String, dynamic>.from(await _request('GET', '/me') as Map);

  Future<List<Map<String, dynamic>>> workspaces() async =>
      _items(await _request('GET', '/workspaces'), 'workspaces');

  Future<void> createWorkspace(String id, String name) async {
    await _request('POST', '/workspaces', body: {'workspace_id': id, 'name': name});
  }

  Future<List<Map<String, dynamic>>> members(String id) async =>
      _items(await _request('GET', '/workspaces/${Uri.encodeComponent(id)}/members'), 'members');

  Future<void> updateMemberRole(String workspaceId, String subject, String role) async =>
      _request('POST',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/members/${Uri.encodeComponent(subject)}/role',
          body: {'role': role});

  Future<void> removeMember(String workspaceId, String subject) async =>
      _request('POST',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/members/${Uri.encodeComponent(subject)}/remove');

  Future<List<Map<String, dynamic>>> approvals(String id, {String? status}) async =>
      _items(await _request('GET', '/workspaces/${Uri.encodeComponent(id)}/approvals',
          query: status == null ? null : {'status': status}), 'approvals');

  Future<List<Map<String, dynamic>>> scans(String id) async =>
      _items(await _request('GET', '/workspaces/${Uri.encodeComponent(id)}/scans'), 'jobs');

  Future<Map<String, dynamic>> requestApproval(Map<String, dynamic> scope, String justification) async =>
      Map<String, dynamic>.from(await _request('POST', '/approvals',
          body: {'scope': scope, 'justification': justification}) as Map);

  Future<void> approve(String id, String reason) async =>
      _request('POST', '/approvals/${Uri.encodeComponent(id)}/approve', body: {'reason': reason});

  Future<void> reject(String id, String reason) async =>
      _request('POST', '/approvals/${Uri.encodeComponent(id)}/reject', body: {'reason': reason});

  Future<Map<String, dynamic>> createEngagement(Map<String, dynamic> scope, String approvalId) async =>
      Map<String, dynamic>.from(await _request('POST', '/engagements',
          body: {'scope': scope, 'approval_id': approvalId}) as Map);

  Future<Map<String, dynamic>> submitScan({
    required String workspaceId,
    required String engagementId,
    required String approvalId,
    required String scanType,
    required String scanner,
    required String target,
  }) async =>
      Map<String, dynamic>.from(await _request('POST', '/scans', body: {
        'workspace_id': workspaceId,
        'engagement_id': engagementId,
        'approval_id': approvalId,
        'scan_type': scanType,
        'scanner': scanner,
        'target': target,
      }) as Map);

  Future<void> revoke(String workspaceId, String engagementId, String reason) async =>
      _request('POST',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/engagements/${Uri.encodeComponent(engagementId)}/revoke',
          body: {'reason': reason});

  Future<Map<String, dynamic>> evidence(String workspaceId, String jobId) async =>
      Map<String, dynamic>.from(await _request('GET',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/scans/${Uri.encodeComponent(jobId)}/evidence') as Map);

  static List<Map<String, dynamic>> _items(dynamic response, String key) {
    if (response is! Map || response[key] is! List) {
      throw const SecurityWorkspaceException('Security API response has an unexpected shape.');
    }
    return (response[key] as List)
        .whereType<Map>()
        .map((item) => Map<String, dynamic>.from(item))
        .toList(growable: false);
  }

  void dispose() => _client.close();
}
), '')}$path')
        .replace(queryParameters: query);
    final headers = {
      'Authorization': 'Bearer $token',
      'Accept': 'application/json',
      if (body != null) 'Content-Type': 'application/json',
    };
    late http.Response response;
    try {
      switch (method) {
        case 'GET':
          response = await _client.get(uri, headers: headers).timeout(const Duration(seconds: 20));
          break;
        case 'POST':
          response = await _client.post(uri, headers: headers, body: jsonEncode(body ?? {}))
              .timeout(const Duration(seconds: 20));
          break;
        default:
          throw const SecurityWorkspaceException('Unsupported API operation.');
      }
    } catch (error) {
      if (error is SecurityWorkspaceException) rethrow;
      throw const SecurityWorkspaceException('Cannot reach the on-prem Security API over HTTPS.');
    }
    dynamic payload;
    try {
      payload = response.body.isEmpty ? <String, dynamic>{} : jsonDecode(response.body);
    } catch (_) {
      throw const SecurityWorkspaceException('Security API returned an invalid response.');
    }
    if (response.statusCode < 200 || response.statusCode >= 300) {
      final detail = payload is Map ? payload['detail'] : null;
      if (response.statusCode == 401) {
        await signOut();
      }
      throw SecurityWorkspaceException(
        detail is String ? detail : 'Security API request failed (${response.statusCode}).',
      );
    }
    return payload;
  }

  Future<Map<String, dynamic>> me() async =>
      Map<String, dynamic>.from(await _request('GET', '/me') as Map);

  Future<List<Map<String, dynamic>>> workspaces() async =>
      _items(await _request('GET', '/workspaces'), 'workspaces');

  Future<void> createWorkspace(String id, String name) async {
    await _request('POST', '/workspaces', body: {'workspace_id': id, 'name': name});
  }

  Future<List<Map<String, dynamic>>> members(String id) async =>
      _items(await _request('GET', '/workspaces/${Uri.encodeComponent(id)}/members'), 'members');

  Future<void> updateMemberRole(String workspaceId, String subject, String role) async =>
      _request('POST',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/members/${Uri.encodeComponent(subject)}/role',
          body: {'role': role});

  Future<void> removeMember(String workspaceId, String subject) async =>
      _request('POST',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/members/${Uri.encodeComponent(subject)}/remove');

  Future<List<Map<String, dynamic>>> approvals(String id, {String? status}) async =>
      _items(await _request('GET', '/workspaces/${Uri.encodeComponent(id)}/approvals',
          query: status == null ? null : {'status': status}), 'approvals');

  Future<List<Map<String, dynamic>>> scans(String id) async =>
      _items(await _request('GET', '/workspaces/${Uri.encodeComponent(id)}/scans'), 'jobs');

  Future<Map<String, dynamic>> requestApproval(Map<String, dynamic> scope, String justification) async =>
      Map<String, dynamic>.from(await _request('POST', '/approvals',
          body: {'scope': scope, 'justification': justification}) as Map);

  Future<void> approve(String id, String reason) async =>
      _request('POST', '/approvals/${Uri.encodeComponent(id)}/approve', body: {'reason': reason});

  Future<void> reject(String id, String reason) async =>
      _request('POST', '/approvals/${Uri.encodeComponent(id)}/reject', body: {'reason': reason});

  Future<Map<String, dynamic>> createEngagement(Map<String, dynamic> scope, String approvalId) async =>
      Map<String, dynamic>.from(await _request('POST', '/engagements',
          body: {'scope': scope, 'approval_id': approvalId}) as Map);

  Future<Map<String, dynamic>> submitScan({
    required String workspaceId,
    required String engagementId,
    required String approvalId,
    required String scanType,
    required String scanner,
    required String target,
  }) async =>
      Map<String, dynamic>.from(await _request('POST', '/scans', body: {
        'workspace_id': workspaceId,
        'engagement_id': engagementId,
        'approval_id': approvalId,
        'scan_type': scanType,
        'scanner': scanner,
        'target': target,
      }) as Map);

  Future<void> revoke(String workspaceId, String engagementId, String reason) async =>
      _request('POST',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/engagements/${Uri.encodeComponent(engagementId)}/revoke',
          body: {'reason': reason});

  Future<Map<String, dynamic>> evidence(String workspaceId, String jobId) async =>
      Map<String, dynamic>.from(await _request('GET',
          '/workspaces/${Uri.encodeComponent(workspaceId)}/scans/${Uri.encodeComponent(jobId)}/evidence') as Map);

  static List<Map<String, dynamic>> _items(dynamic response, String key) {
    if (response is! Map || response[key] is! List) {
      throw const SecurityWorkspaceException('Security API response has an unexpected shape.');
    }
    return (response[key] as List)
        .whereType<Map>()
        .map((item) => Map<String, dynamic>.from(item))
        .toList(growable: false);
  }

  void dispose() => _client.close();
}
