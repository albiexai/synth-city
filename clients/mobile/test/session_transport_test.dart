import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

const _header = 'X-Synth-City-User-Session';
const _marker = 'synthetic-phone-session';

Future<Uri> _server(Future<void> Function(HttpRequest) serve) async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  addTearDown(() => server.close(force: true));
  server.listen((request) async {
    await serve(request);
    await request.response.close();
  });
  return Uri.parse('http://127.0.0.1:${server.port}');
}

// Advertise a longer body than we send. A normal HttpResponse.close would
// complete a chunked body, so take over the socket after reading the request.
Future<Uri> _incompleteResponse(int status, {required bool stall}) async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  addTearDown(() => server.close(force: true));
  server.listen((request) async {
    await request.drain<void>();
    final socket = await request.response.detachSocket(writeHeaders: false);
    addTearDown(socket.destroy);
    socket.write(
      'HTTP/1.1 $status Fixture\r\n'
      'Content-Length: 256\r\n'
      'Retry-After: 47\r\n'
      'Connection: close\r\n\r\n'
      '{"detail":"partial',
    );
    await socket.flush();
    if (!stall) await socket.close();
  });
  return Uri.parse('http://127.0.0.1:${server.port}');
}

void main() {
  test('only the exact word of the factory gives a session control', () async {
    for (final (sent, control) in [
      (true, true),
      (false, false),
      (null, null),
      ('true', null),
      (1, null),
    ]) {
      final base = await _server((request) async {
        request.response.write(jsonEncode({'supervisor_control': ?sent}));
      });
      final client = FactoryClient();
      addTearDown(client.close);
      final candidate = PhoneSession(base, _marker);
      final identity = await client.authMe(candidate);
      expect(identity.supervisorControl, control, reason: '$sent');
      final kept = candidate.withControl(identity.supervisorControl);
      expect(kept.control, control);
      expect(kept.tokenFor(base), _marker);
      expect(candidate.control, isNull);
    }
  });

  test('session binding uses scheme, host and effective port', () {
    final session = PhoneSession(Uri.parse('https://ONE.invalid:443/'), _marker);
    expect(session.tokenFor(Uri.parse('https://one.invalid/x?q=1')), _marker);
    expect(session.toString(), isNot(contains(_marker)));
    for (final target in [
      'http://one.invalid:443',
      'https://one.invalid:8443',
      'https://one.invalid.example',
      'https://one.invalid.',
      'https://user@one.invalid',
    ]) {
      expect(() => session.tokenFor(Uri.parse(target)), throwsA(isA<FactoryReadException>()));
    }
  });

  test('a stale source cannot send another origin’s session on GET or POST', () async {
    var hits = 0;
    final other = await _server((_) async { hits++; });
    final issuer = Uri.parse('https://factory.invalid');
    final client = FactoryClient(credentialSource: (_) => PhoneSession(issuer, _marker));
    addTearDown(client.close);
    await expectLater(client.factoryName(other), throwsA(isA<FactoryReadException>()));
    await expectLater(client.postAuth(other, AuthPost.signOut), throwsA(isA<FactoryReadException>()));
    expect(hits, 0);
  });

  test('GET and sign-out send only the matching header; start and poll are anonymous', () async {
    final log = <(String, String, String?, String)>[];
    final base = await _server((request) async {
      final body = await utf8.decoder.bind(request).join();
      expect(request.headers.value(HttpHeaders.authorizationHeader), isNull);
      expect(request.headers.value(HttpHeaders.cookieHeader), isNull);
      expect(request.uri.query, isEmpty);
      expect(body, isNot(contains(_marker)));
      if (request.method == 'POST') {
        expect(request.headers.contentType?.mimeType, 'application/json');
      }
      log.add((request.method, request.uri.path, request.headers.value(_header), body));
      if (request.uri.path.endsWith('/poll')) {
        request.response.statusCode = 429;
        request.response.headers.set(HttpHeaders.retryAfterHeader, '30');
      } else {
        request.response.write('{}');
      }
    });
    var calls = 0;
    final client = FactoryClient(credentialSource: (_) {
      calls++;
      return PhoneSession(base, _marker);
    });
    addTearDown(client.close);
    await client.factoryName(base);
    await client.postAuth(base, AuthPost.start, body: {'client': 'mobile'});
    final poll = await client.postAuth(base, AuthPost.poll, body: {'handle': 'fixture'});
    expect(poll.statusCode, 429);
    expect(poll.retryAfter, '30');
    expect(client.retryIn(base), Duration.zero);
    await client.postAuth(base, AuthPost.signOut);
    expect(calls, 2);
    expect(log, [
      ('GET', '/api/v1/status', _marker, ''),
      ('POST', '/api/v1/auth/github/device/start', null, '{"client":"mobile"}'),
      ('POST', '/api/v1/auth/github/device/poll', null, '{"handle":"fixture"}'),
      ('POST', '/api/v1/auth/sign-out', _marker, '{}'),
    ]);
  });

  for (final (status, payload, code) in [
    (202, '{"status":"pending"}', null),
    (202, '{"status":"slow_down","interval_seconds":15}', null),
    (429, '{"detail":"slow_down"}', 'slow_down'),
    (400, '{"detail":"github_state_invalid"}', 'github_state_invalid'),
    (403, '{"detail":{"code":"not_team_member"}}', 'not_team_member'),
  ]) {
    test('anonymous poll preserves $status $payload without Retry-After', () async {
      final base = await _server((request) async {
        await request.drain<void>();
        expect(request.headers.value(_header), isNull);
        expect(request.headers.value(HttpHeaders.acceptEncodingHeader), 'identity');
        request.response
          ..statusCode = status
          ..write(payload);
      });
      final client = FactoryClient();
      addTearDown(client.close);
      final poll = await client.postAuth(base, AuthPost.poll, body: {'handle': 'fixture'});
      expect(poll.statusCode, status);
      expect(utf8.decode(poll.body), payload);
      expect(poll.detailCode, code);
      expect(poll.retryAfter, isNull);
      expect(client.retryIn(base), Duration.zero);
    });
  }

  for (final stall in [true, false]) {
    final failure = stall ? 'stalled' : 'truncated';
    test('a $failure 429 read stores the shared cooldown from headers', () async {
      final base = await _incompleteResponse(429, stall: stall);
      final now = DateTime.utc(2026, 12, 13);
      final client = FactoryClient(now: () => now);
      addTearDown(client.close);
      const delay = Duration(seconds: 47);
      final limited = throwsA(isA<FactoryRateLimited>().having(
        (error) => error.retryAt, 'retryAt', now.add(delay),
      ));
      await expectLater(client.factoryName(base).timeout(const Duration(seconds: 5)), limited);
      expect(client.retryIn(base), delay);
      await expectLater(client.teams(base), limited);
    });

    test('a $failure 429 poll keeps Retry-After without a partial body', () async {
      final base = await _incompleteResponse(429, stall: stall);
      final client = FactoryClient();
      addTearDown(client.close);
      final poll = await client.postAuth(base, AuthPost.poll).timeout(const Duration(seconds: 5));
      expect(poll.statusCode, 429);
      expect(poll.body, isEmpty);
      expect(poll.retryAfter, '47');
      expect(client.retryIn(base), Duration.zero);
    });
  }

  for (final status in [202, 400, 403]) {
    test('a truncated $status poll preserves status without a partial body', () async {
      final base = await _incompleteResponse(status, stall: false);
      final client = FactoryClient();
      addTearDown(client.close);
      final poll = await client.postAuth(base, AuthPost.poll);
      expect(poll.statusCode, status);
      expect(poll.body, isEmpty);
      expect(client.retryIn(base), Duration.zero);
    });
  }

  test('a truncated 200 still fails the request', () async {
    final base = await _incompleteResponse(200, stall: false);
    final client = FactoryClient();
    addTearDown(client.close);
    await expectLater(client.postAuth(base, AuthPost.poll), throwsA(isA<FactoryReadException>()));
  });

  test('poll keeps the 8 KiB boundary and drops oversized or encoded bodies', () async {
    var index = 0;
    final base = await _server((request) async {
      await request.drain<void>();
      final response = request.response;
      final i = index++;
      response.statusCode = i < 2 ? 202 : 429;
      if (i >= 2) response.headers.set(HttpHeaders.retryAfterHeader, '7');
      if (i == 3) response.headers.set(HttpHeaders.contentEncodingHeader, 'gzip');
      final size = [8192, 8193, 8193, 128][i];
      if (i != 2) response.contentLength = size;
      response.write('{"detail":"slow_down"}'.padRight(size));
    });
    final client = FactoryClient();
    addTearDown(client.close);
    for (final (status, length) in [(202, 8192), (202, 0), (429, 0), (429, 0)]) {
      final poll = await client.postAuth(base, AuthPost.poll, body: {'handle': 'fixture'});
      expect(poll.statusCode, status);
      expect(poll.body, hasLength(length));
      expect(poll.retryAfter, status == 429 ? '7' : isNull);
    }
  });

  test('no GET or POST redirect is followed, even on the same origin', () async {
    var followed = 0;
    final other = await _server((_) async { followed++; });
    var issued = 0;
    final source = await _server((request) async {
      await request.drain<void>();
      if (request.uri.path == '/next') {
        followed++;
        return;
      }
      expect(request.headers.value(_header), _marker);
      request.response.statusCode = [301, 302, 303, 307, 308][issued ~/ 4];
      request.response.headers.set('location', issued % 4 < 2 ? '$other/next' : '/next');
      issued++;
    });
    final client = FactoryClient(credentialSource: (_) => PhoneSession(source, _marker));
    addTearDown(client.close);
    for (var i = 0; i < 10; i++) {
      await expectLater(client.factoryName(source), throwsA(isA<FactoryReadException>()));
      final reply = await client.postAuth(source, AuthPost.signOut);
      expect(reply.statusCode, inInclusiveRange(300, 399));
    }
    expect(issued, 20);
    expect(followed, 0);
  });
}
