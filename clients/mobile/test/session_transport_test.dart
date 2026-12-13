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

void main() {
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
