import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter/foundation.dart' show kDebugMode;

part 'work_items.dart';

const _maxResponseBytes = 1024 * 1024;
const _readTimeout = Duration(seconds: 15);

/// Returns the Authorization header value for this origin, or null for a
/// public read. The prototype deliberately has no platform credential source.
typedef CredentialSource = FutureOr<String?> Function(Uri origin);

abstract interface class FactoryTransport {
  Future<FactoryResponse> get(Uri uri, {String? authorization});
  void close();
}

final class FactoryResponse {
  const FactoryResponse(this.statusCode, this.body);

  final int statusCode;
  final List<int> body;
}

class FactoryReadException implements Exception {
  const FactoryReadException();

  @override
  String toString() => 'Factory read unavailable.';
}

final class SignInRequired extends FactoryReadException {
  const SignInRequired();

  @override
  String toString() => 'Sign-in required.';
}

typedef _Json = Map<String, Object?>;
typedef _Envelope = ({_Json data, DateTime generatedAt});

final class Overview {
  Overview._(this.generatedAt, Map<String, int> counts)
    : counts = Map.unmodifiable(counts);

  final DateTime generatedAt;
  final Map<String, int> counts;

  static const _categories = [
    'total',
    'attention',
    'review',
    'active',
    'queued',
    'waiting',
    'split',
    'finished',
    'unknown',
  ];

  static Overview _decode(_Envelope envelope) {
    final raw = envelope.data['counts'];
    if (raw is! Map<String, dynamic>) throw const FactoryReadException();
    final counts = <String, int>{};
    for (final category in _categories) {
      // The v1 schema omits these two additive categories at zero.
      if ((category == 'split' || category == 'waiting') &&
          !raw.containsKey(category)) {
        counts[category] = 0;
        continue;
      }
      final Object? value = raw[category];
      if (value is! int || value < 0) throw const FactoryReadException();
      counts[category] = value;
    }
    return Overview._(envelope.generatedAt, counts);
  }
}

// DateTime.parse alone interprets missing offsets using the device's time
// zone and silently carries overflowing months, days and times forward.
final _instant = RegExp(
  r'^(\d{4})-(\d{2})-(\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d'
  r'(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$',
);

DateTime _parseInstant(Object? value) {
  if (value is! String) throw const FactoryReadException();
  final match = _instant.firstMatch(value);
  if (match == null) throw const FactoryReadException();
  final month = int.parse(match[2]!);
  final day = int.parse(match[3]!);
  final date = DateTime.utc(int.parse(match[1]!), month, day);
  if (date.month != month || date.day != day) {
    throw const FactoryReadException();
  }
  return DateTime.parse(value);
}

final class FactoryClient {
  FactoryClient({
    FactoryTransport? transport,
    CredentialSource? credentialSource,
  }) : _transport = transport ?? _IoTransport(),
       _credentialSource = credentialSource ?? _noCredential;

  final FactoryTransport _transport;
  final CredentialSource _credentialSource;
  bool _closed = false;

  static String? _noCredential(Uri _) => null;

  // Validate the text before Uri parsing can normalize away dot segments,
  // escapes, empty userinfo, or a backslash. A single root slash is harmless.
  static final _origin = RegExp(
    r'^https?://(?:\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]+))?/?$',
    caseSensitive: false,
  );

  static Uri parseOrigin(String raw) {
    const invalid = FormatException(
      'Enter an HTTP or HTTPS controller origin.',
    );
    final input = raw.trim();
    final match = _origin.firstMatch(input);
    if (match == null) throw invalid;
    final portText = match[1];
    if (portText != null) {
      final port = int.tryParse(portText);
      if (port == null || port < 1 || port > 65535) throw invalid;
    }
    final uri = Uri.tryParse(input);
    if (uri == null || uri.host.isEmpty) throw invalid;
    return uri.replace(path: '');
  }

  static final _invalidHeader = RegExp(r'[^\x20-\x7e]');

  Future<Overview> overview(Uri origin) async =>
      Overview._decode(await _read(origin, '/api/v1/factory/overview'));

  static const _workPath = '/api/v1/factory/work-items';

  Future<WorkPage> workItems(
    Uri origin, {
    required String category,
    int? teamId,
    String? cursor,
  }) async {
    if (teamId != null && teamId <= 0) throw const FactoryReadException();
    final envelope = await _read(
      origin,
      _workPath,
      query: {
        'category': category,
        if (teamId != null) 'team_id': '$teamId',
        if (cursor != null) 'cursor': cursor,
      },
    );
    return WorkPage._decode(envelope.data, category, teamId);
  }

  Future<WorkItem> workItem(Uri origin, int id) async {
    if (id <= 0) throw const FactoryReadException();
    final envelope = await _read(origin, '$_workPath/$id', itemDetail: true);
    final item = WorkItem._decode(envelope.data['work_item']);
    if (item.id != id) throw const FactoryReadException();
    return item;
  }

  Future<_Envelope> _read(
    Uri origin,
    String path, {
    Map<String, String>? query,
    bool itemDetail = false,
  }) async {
    if (_closed) throw const FactoryReadException();
    try {
      final base = parseOrigin(origin.toString());
      final authorization = await Future<String?>.sync(
        () => _credentialSource(base),
      ).timeout(_readTimeout);
      // Match the emulator's debug network policy even on platforms where
      // dart:io can open cleartext sockets independently of that policy.
      if (_closed ||
          (base.scheme != 'https' &&
              !(kDebugMode && base.host == '127.0.0.1')) ||
          (authorization != null &&
              (authorization.isEmpty ||
                  _invalidHeader.hasMatch(authorization)))) {
        throw const FactoryReadException();
      }
      final response = await _transport.get(
        base.replace(path: path, queryParameters: query),
        authorization: authorization,
      );
      if (_closed) throw const FactoryReadException();
      if (response.statusCode == HttpStatus.unauthorized) {
        throw const SignInRequired();
      }
      if (itemDetail && response.statusCode == HttpStatus.notFound) {
        throw const WorkItemGone();
      }
      if (response.statusCode != HttpStatus.ok ||
          response.body.length > _maxResponseBytes) {
        throw const FactoryReadException();
      }
      final Object? data = jsonDecode(utf8.decode(response.body));
      if (data is! _Json ||
          data['schema_version'] is! int ||
          data['schema_version'] != 1) {
        throw const FactoryReadException();
      }
      return (data: data, generatedAt: _parseInstant(data['generated_at']));
    } on FactoryReadException {
      rethrow;
    } on Exception {
      // Socket, credential-source and codec exceptions may embed the request
      // or part of the untrusted response. Never surface those details.
      throw const FactoryReadException();
    }
  }

  void close() {
    if (_closed) return;
    _closed = true;
    _transport.close();
  }
}

final class _IoTransport implements FactoryTransport {
  final _active = <HttpClient>{};

  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) async {
    // A read owns its socket pool. A timeout, oversized body, or close can
    // tear it down immediately without cancelling reads for another origin.
    final client = HttpClient()
      ..autoUncompress = false
      ..connectionTimeout = _readTimeout
      ..findProxy = (_) => 'DIRECT';
    _active.add(client);
    try {
      return await _read(client, uri, authorization).timeout(_readTimeout);
    } finally {
      _active.remove(client);
      client.close(force: true);
    }
  }

  static Future<FactoryResponse> _read(
    HttpClient client,
    Uri uri,
    String? authorization,
  ) async {
    final request = await client.getUrl(uri);
    request.followRedirects = false;
    request.headers.set(HttpHeaders.acceptHeader, 'application/json');
    // Keep the byte ceiling meaningful even for hostile compressed input.
    request.headers.set(HttpHeaders.acceptEncodingHeader, 'identity');
    if (authorization != null) {
      request.headers.set(HttpHeaders.authorizationHeader, authorization);
    }
    final response = await request.close();
    if (response.statusCode != HttpStatus.ok) {
      return FactoryResponse(response.statusCode, const []);
    }
    final encoding = response.headers.value(HttpHeaders.contentEncodingHeader);
    if ((encoding != null && encoding.toLowerCase() != 'identity') ||
        response.contentLength > _maxResponseBytes) {
      throw const FactoryReadException();
    }
    final bytes = BytesBuilder(copy: false);
    await for (final chunk in response) {
      // Chunked responses have no declared length.
      if (chunk.length > _maxResponseBytes - bytes.length) {
        throw const FactoryReadException();
      }
      bytes.add(chunk);
    }
    return FactoryResponse(response.statusCode, bytes.takeBytes());
  }

  @override
  void close() {
    for (final client in _active) {
      client.close(force: true);
    }
  }
}
