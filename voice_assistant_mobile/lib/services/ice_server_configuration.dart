import 'dart:async';
import 'dart:convert';
import 'dart:io';

class IceServerConfiguration {
  IceServerConfiguration._({required this.iceServers, required this.expiresAt, required this.credentialTtlSeconds});
  final List<Map<String, dynamic>> iceServers;
  final DateTime expiresAt;
  final int credentialTtlSeconds;

  static IceServerConfiguration fromJson(dynamic value, {DateTime? now, String? expectedDeviceId}) {
    const rootFields = {'ice_servers', 'expires_at_ms', 'credential_ttl_seconds'};
    if (value is! Map || value.keys.toSet().difference(rootFields).isNotEmpty || value.keys.toSet().length != rootFields.length) {
      throw const FormatException('ICE configuration has an invalid shape');
    }
    final rawServers = value['ice_servers'];
    final expiryMs = value['expires_at_ms'];
    final ttl = value['credential_ttl_seconds'];
    if (rawServers is! List || rawServers.isEmpty || rawServers.length > 8 || expiryMs is! int || ttl is! int || ttl < 60 || ttl > 1800) {
      throw const FormatException('ICE configuration is incomplete');
    }
    final expiry = DateTime.fromMillisecondsSinceEpoch(expiryMs, isUtc: true);
    final remaining = expiry.difference((now ?? DateTime.now()).toUtc());
    if (remaining <= Duration.zero || remaining > Duration(seconds: ttl + 30)) {
      throw const FormatException('ICE credentials are expired or have an invalid lifetime');
    }
    final servers = <Map<String, dynamic>>[];
    for (final raw in rawServers) {
      const fields = {'urls', 'username', 'credential', 'credentialType'};
      if (raw is! Map || raw.keys.toSet().difference(fields).isNotEmpty) {
        throw const FormatException('ICE server entry has unsupported fields');
      }
      final urls = raw['urls'];
      if (urls is! List || urls.isEmpty || urls.length > 8) throw const FormatException('ICE server URLs are invalid');
      final normalized = <String>[];
      for (final item in urls) {
        if (item is! String || item.length > 2048) throw const FormatException('ICE server URL is invalid');
        _validateIceUrl(item);
        if (!normalized.contains(item)) normalized.add(item);
      }
      final usesTurn = normalized.any((url) => url.startsWith('turn:') || url.startsWith('turns:'));
      final usesStun = normalized.any((url) => url.startsWith('stun:') || url.startsWith('stuns:'));
      if (usesTurn && usesStun) throw const FormatException('STUN and TURN URLs must use separate ICE entries');
      final username = raw['username'];
      final credential = raw['credential'];
      final credentialType = raw['credentialType'];
      if (usesTurn) {
        if (username is! String || !RegExp(r'^[0-9]{10}:[0-9a-f]{32}.hasMatch(username) || credential is! String || credentialType != 'password') {
          throw const FormatException('TURN credentials are missing or invalid');
        }
        if (expectedDeviceId != null && !username.endsWith(':$expectedDeviceId')) {
          throw const FormatException('TURN credential is bound to a different device');
        }
        try {
          if (base64.decode(credential).length != 20) throw const FormatException('TURN credential has an invalid length');
        } catch (_) {
          throw const FormatException('TURN credential is malformed');
        }
        if (int.parse(username.split(':').first) != expiry.millisecondsSinceEpoch ~/ 1000) {
          throw const FormatException('TURN credential expiry does not match the ICE response');
        }
      } else if (username != null || credential != null || credentialType != null) {
        throw const FormatException('STUN entries must not contain credentials');
      }
      final server = <String, dynamic>{'urls': normalized};
      if (usesTurn) {
        server['username'] = username;
        server['credential'] = credential;
        server['credentialType'] = credentialType;
      }
      servers.add(server);
    }
    return IceServerConfiguration._(iceServers: List.unmodifiable(servers), expiresAt: expiry, credentialTtlSeconds: ttl);
  }

  static void _validateIceUrl(String value) {
    final match = RegExp(r'^(stun|stuns|turn|turns):([^?#]+)(?:\\?([^#]+))?.firstMatch(value);
    if (match == null) throw const FormatException('ICE URL scheme or format is unsupported');
    final scheme = match.group(1)!;
    final authority = match.group(2)!;
    final query = match.group(3);
    if (authority.contains('@') || authority.contains('/') || authority.contains(String.fromCharCode(92)) || authority.trim() != authority || authority.isEmpty) {
      throw const FormatException('ICE URL authority is invalid');
    }
    if (query != null && ((scheme != 'turn' && scheme != 'turns') || (query != 'transport=udp' && query != 'transport=tcp'))) {
      throw const FormatException('ICE URL query is unsupported');
    }
    final hostPort = Uri.parse('//$authority');
    if (hostPort.host.isEmpty || hostPort.userInfo.isNotEmpty) throw const FormatException('ICE URL host is invalid');
    final port = hostPort.port;
    if (hostPort.hasPort && (port < 1 || port > 65535)) throw const FormatException('ICE URL port is invalid');
  }

  static Future<IceServerConfiguration> fetch({required Uri desktopEndpoint, required String sessionId, required String accessTicket, required String deviceId, HttpClient? httpClient}) async {
    if (desktopEndpoint.scheme != 'https' || desktopEndpoint.host.isEmpty || desktopEndpoint.userInfo.isNotEmpty || desktopEndpoint.hasQuery || desktopEndpoint.hasFragment || (desktopEndpoint.path.isNotEmpty && desktopEndpoint.path != '/') || sessionId.isEmpty || accessTicket.isEmpty || deviceId.isEmpty) {
      throw const FormatException('A trusted HTTPS endpoint and active remote session are required');
    }
    final client = httpClient ?? (HttpClient()..connectionTimeout = const Duration(seconds: 5));
    final ownsClient = httpClient == null;
    try {
      final uri = desktopEndpoint.replace(path: '/remote/ice-servers');
      final request = await client.getUrl(uri).timeout(const Duration(seconds: 5));
      request.followRedirects = false;
      request.headers
        ..set('x-voiceassistant-session-id', sessionId)
        ..set('x-voiceassistant-session-ticket', accessTicket)
        ..set('x-voiceassistant-device-id', deviceId)
        ..set(HttpHeaders.acceptHeader, ContentType.json.mimeType);
      final response = await request.close().timeout(const Duration(seconds: 5));
      if (response.isRedirect || !(response.headers.value(HttpHeaders.cacheControlHeader) ?? '').contains('no-store')) {
        throw const FormatException('ICE response caching policy is invalid');
      }
      final bytes = await response.fold<List<int>>(<int>[], (buffer, chunk) {
        if (buffer.length + chunk.length > 32768) throw const FormatException('ICE response is too large');
        buffer.addAll(chunk);
        return buffer;
      }).timeout(const Duration(seconds: 5));
      final decoded = jsonDecode(utf8.decode(bytes));
      if (response.statusCode < 200 || response.statusCode >= 300) throw StateError('Desktop rejected ICE configuration request');
      return IceServerConfiguration.fromJson(decoded, expectedDeviceId: deviceId);
    } finally {
      if (ownsClient) client.close(force: true);
    }
  }
}).hasMatch(username) || credential is! String || credentialType != 'password') {
          throw const FormatException('TURN credentials are missing or invalid');
        }
        if (expectedDeviceId != null && !username.endsWith(':$expectedDeviceId')) {
          throw const FormatException('TURN credential is bound to a different device');
        }
        try {
          if (base64.decode(credential).length != 20) throw const FormatException('TURN credential has an invalid length');
        } catch (_) {
          throw const FormatException('TURN credential is malformed');
        }
        if (int.parse(username.split(':').first) != expiry.millisecondsSinceEpoch ~/ 1000) {
          throw const FormatException('TURN credential expiry does not match the ICE response');
        }
      } else if (username != null || credential != null || credentialType != null) {
        throw const FormatException('STUN entries must not contain credentials');
      }
      final server = <String, dynamic>{'urls': normalized};
      if (usesTurn) {
        server['username'] = username;
        server['credential'] = credential;
        server['credentialType'] = credentialType;
      }
      servers.add(server);
    }
    return IceServerConfiguration._(iceServers: List.unmodifiable(servers), expiresAt: expiry, credentialTtlSeconds: ttl);
  }

  static void _validateIceUrl(String value) {
    final match = RegExp('^(stun|stuns|turn|turns):([^?#]+)(?:\\?([^#]+))?$').firstMatch(value);
    if (match == null) throw const FormatException('ICE URL scheme or format is unsupported');
    final scheme = match.group(1)!;
    final authority = match.group(2)!;
    final query = match.group(3);
    if (authority.contains('@') || authority.contains('/') || authority.contains(String.fromCharCode(92)) || authority.trim() != authority || authority.isEmpty) {
      throw const FormatException('ICE URL authority is invalid');
    }
    if (query != null && ((scheme != 'turn' && scheme != 'turns') || (query != 'transport=udp' && query != 'transport=tcp'))) {
      throw const FormatException('ICE URL query is unsupported');
    }
    final hostPort = Uri.parse('//$authority');
    if (hostPort.host.isEmpty || hostPort.userInfo.isNotEmpty) throw const FormatException('ICE URL host is invalid');
    final port = hostPort.port;
    if (hostPort.hasPort && (port < 1 || port > 65535)) throw const FormatException('ICE URL port is invalid');
  }

  static Future<IceServerConfiguration> fetch({required Uri desktopEndpoint, required String sessionId, required String accessTicket, required String deviceId, HttpClient? httpClient}) async {
    if (desktopEndpoint.scheme != 'https' || desktopEndpoint.host.isEmpty || desktopEndpoint.userInfo.isNotEmpty || desktopEndpoint.hasQuery || desktopEndpoint.hasFragment || (desktopEndpoint.path.isNotEmpty && desktopEndpoint.path != '/') || sessionId.isEmpty || accessTicket.isEmpty || deviceId.isEmpty) {
      throw const FormatException('A trusted HTTPS endpoint and active remote session are required');
    }
    final client = httpClient ?? (HttpClient()..connectionTimeout = const Duration(seconds: 5));
    final ownsClient = httpClient == null;
    try {
      final uri = desktopEndpoint.replace(path: '/remote/ice-servers');
      final request = await client.getUrl(uri).timeout(const Duration(seconds: 5));
      request.followRedirects = false;
      request.headers
        ..set('x-voiceassistant-session-id', sessionId)
        ..set('x-voiceassistant-session-ticket', accessTicket)
        ..set('x-voiceassistant-device-id', deviceId)
        ..set(HttpHeaders.acceptHeader, ContentType.json.mimeType);
      final response = await request.close().timeout(const Duration(seconds: 5));
      if (response.isRedirect || !(response.headers.value(HttpHeaders.cacheControlHeader) ?? '').contains('no-store')) {
        throw const FormatException('ICE response caching policy is invalid');
      }
      final bytes = await response.fold<List<int>>(<int>[], (buffer, chunk) {
        if (buffer.length + chunk.length > 32768) throw const FormatException('ICE response is too large');
        buffer.addAll(chunk);
        return buffer;
      }).timeout(const Duration(seconds: 5));
      final decoded = jsonDecode(utf8.decode(bytes));
      if (response.statusCode < 200 || response.statusCode >= 300) throw StateError('Desktop rejected ICE configuration request');
      return IceServerConfiguration.fromJson(decoded, expectedDeviceId: deviceId);
    } finally {
      if (ownsClient) client.close(force: true);
    }
  }
}).firstMatch(value);
    if (match == null) throw const FormatException('ICE URL scheme or format is unsupported');
    final scheme = match.group(1)!;
    final authority = match.group(2)!;
    final query = match.group(3);
    if (authority.contains('@') || authority.contains('/') || authority.contains(String.fromCharCode(92)) || authority.trim() != authority || authority.isEmpty) {
      throw const FormatException('ICE URL authority is invalid');
    }
    if (query != null && ((scheme != 'turn' && scheme != 'turns') || (query != 'transport=udp' && query != 'transport=tcp'))) {
      throw const FormatException('ICE URL query is unsupported');
    }
    final hostPort = Uri.parse('//$authority');
    if (hostPort.host.isEmpty || hostPort.userInfo.isNotEmpty) throw const FormatException('ICE URL host is invalid');
    final port = hostPort.port;
    if (hostPort.hasPort && (port < 1 || port > 65535)) throw const FormatException('ICE URL port is invalid');
  }

  static Future<IceServerConfiguration> fetch({required Uri desktopEndpoint, required String sessionId, required String accessTicket, required String deviceId, HttpClient? httpClient}) async {
    if (desktopEndpoint.scheme != 'https' || desktopEndpoint.host.isEmpty || desktopEndpoint.userInfo.isNotEmpty || desktopEndpoint.hasQuery || desktopEndpoint.hasFragment || (desktopEndpoint.path.isNotEmpty && desktopEndpoint.path != '/') || sessionId.isEmpty || accessTicket.isEmpty || deviceId.isEmpty) {
      throw const FormatException('A trusted HTTPS endpoint and active remote session are required');
    }
    final client = httpClient ?? (HttpClient()..connectionTimeout = const Duration(seconds: 5));
    final ownsClient = httpClient == null;
    try {
      final uri = desktopEndpoint.replace(path: '/remote/ice-servers');
      final request = await client.getUrl(uri).timeout(const Duration(seconds: 5));
      request.followRedirects = false;
      request.headers
        ..set('x-voiceassistant-session-id', sessionId)
        ..set('x-voiceassistant-session-ticket', accessTicket)
        ..set('x-voiceassistant-device-id', deviceId)
        ..set(HttpHeaders.acceptHeader, ContentType.json.mimeType);
      final response = await request.close().timeout(const Duration(seconds: 5));
      if (response.isRedirect || !(response.headers.value(HttpHeaders.cacheControlHeader) ?? '').contains('no-store')) {
        throw const FormatException('ICE response caching policy is invalid');
      }
      final bytes = await response.fold<List<int>>(<int>[], (buffer, chunk) {
        if (buffer.length + chunk.length > 32768) throw const FormatException('ICE response is too large');
        buffer.addAll(chunk);
        return buffer;
      }).timeout(const Duration(seconds: 5));
      final decoded = jsonDecode(utf8.decode(bytes));
      if (response.statusCode < 200 || response.statusCode >= 300) throw StateError('Desktop rejected ICE configuration request');
      return IceServerConfiguration.fromJson(decoded, expectedDeviceId: deviceId);
    } finally {
      if (ownsClient) client.close(force: true);
    }
  }
}).hasMatch(username) || credential is! String || credentialType != 'password') {
          throw const FormatException('TURN credentials are missing or invalid');
        }
        if (expectedDeviceId != null && !username.endsWith(':$expectedDeviceId')) {
          throw const FormatException('TURN credential is bound to a different device');
        }
        try {
          if (base64.decode(credential).length != 20) throw const FormatException('TURN credential has an invalid length');
        } catch (_) {
          throw const FormatException('TURN credential is malformed');
        }
        if (int.parse(username.split(':').first) != expiry.millisecondsSinceEpoch ~/ 1000) {
          throw const FormatException('TURN credential expiry does not match the ICE response');
        }
      } else if (username != null || credential != null || credentialType != null) {
        throw const FormatException('STUN entries must not contain credentials');
      }
      final server = <String, dynamic>{'urls': normalized};
      if (usesTurn) {
        server['username'] = username;
        server['credential'] = credential;
        server['credentialType'] = credentialType;
      }
      servers.add(server);
    }
    return IceServerConfiguration._(iceServers: List.unmodifiable(servers), expiresAt: expiry, credentialTtlSeconds: ttl);
  }

  static void _validateIceUrl(String value) {
    final match = RegExp('^(stun|stuns|turn|turns):([^?#]+)(?:\\?([^#]+))?$').firstMatch(value);
    if (match == null) throw const FormatException('ICE URL scheme or format is unsupported');
    final scheme = match.group(1)!;
    final authority = match.group(2)!;
    final query = match.group(3);
    if (authority.contains('@') || authority.contains('/') || authority.contains(String.fromCharCode(92)) || authority.trim() != authority || authority.isEmpty) {
      throw const FormatException('ICE URL authority is invalid');
    }
    if (query != null && ((scheme != 'turn' && scheme != 'turns') || (query != 'transport=udp' && query != 'transport=tcp'))) {
      throw const FormatException('ICE URL query is unsupported');
    }
    final hostPort = Uri.parse('//$authority');
    if (hostPort.host.isEmpty || hostPort.userInfo.isNotEmpty) throw const FormatException('ICE URL host is invalid');
    final port = hostPort.port;
    if (hostPort.hasPort && (port < 1 || port > 65535)) throw const FormatException('ICE URL port is invalid');
  }

  static Future<IceServerConfiguration> fetch({required Uri desktopEndpoint, required String sessionId, required String accessTicket, required String deviceId, HttpClient? httpClient}) async {
    if (desktopEndpoint.scheme != 'https' || desktopEndpoint.host.isEmpty || desktopEndpoint.userInfo.isNotEmpty || desktopEndpoint.hasQuery || desktopEndpoint.hasFragment || (desktopEndpoint.path.isNotEmpty && desktopEndpoint.path != '/') || sessionId.isEmpty || accessTicket.isEmpty || deviceId.isEmpty) {
      throw const FormatException('A trusted HTTPS endpoint and active remote session are required');
    }
    final client = httpClient ?? (HttpClient()..connectionTimeout = const Duration(seconds: 5));
    final ownsClient = httpClient == null;
    try {
      final uri = desktopEndpoint.replace(path: '/remote/ice-servers');
      final request = await client.getUrl(uri).timeout(const Duration(seconds: 5));
      request.followRedirects = false;
      request.headers
        ..set('x-voiceassistant-session-id', sessionId)
        ..set('x-voiceassistant-session-ticket', accessTicket)
        ..set('x-voiceassistant-device-id', deviceId)
        ..set(HttpHeaders.acceptHeader, ContentType.json.mimeType);
      final response = await request.close().timeout(const Duration(seconds: 5));
      if (response.isRedirect || !(response.headers.value(HttpHeaders.cacheControlHeader) ?? '').contains('no-store')) {
        throw const FormatException('ICE response caching policy is invalid');
      }
      final bytes = await response.fold<List<int>>(<int>[], (buffer, chunk) {
        if (buffer.length + chunk.length > 32768) throw const FormatException('ICE response is too large');
        buffer.addAll(chunk);
        return buffer;
      }).timeout(const Duration(seconds: 5));
      final decoded = jsonDecode(utf8.decode(bytes));
      if (response.statusCode < 200 || response.statusCode >= 300) throw StateError('Desktop rejected ICE configuration request');
      return IceServerConfiguration.fromJson(decoded, expectedDeviceId: deviceId);
    } finally {
      if (ownsClient) client.close(force: true);
    }
  }
}