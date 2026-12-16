import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

Map<String, dynamic> _fixture(String version) {
  final file = File(
    '../../backend/tests/factory/fixtures/$version/overview.json',
  );
  final fixtures = jsonDecode(file.readAsStringSync()) as Map<String, dynamic>;
  return fixtures['normal']['response'] as Map<String, dynamic>;
}

FactoryResponse _json(Object? value) =>
    FactoryResponse(HttpStatus.ok, utf8.encode(jsonEncode(value)));

final class _RecordingTransport implements FactoryTransport {
  _RecordingTransport(this.response);

  final FactoryResponse response;
  final requests = <({Uri uri, String? session})>[];
  bool closed = false;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    requests.add((uri: uri, session: session));
    return response;
  }

  @override
  void close() => closed = true;
}

void main() {
  final origin = Uri.parse('https://factory.example:8443');
  final endpoint = origin.resolve('/api/v1/factory/overview');
  const marker = 'synthetic-test-value';

  for (final version in ['v1-p04', 'v1']) {
    test('reads frozen $version overview without a credential', () async {
      final fixture = _fixture(version);
      final transport = _RecordingTransport(_json(fixture));
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);

      final overview = await client.overview(origin);

      expect(transport.requests, [(uri: endpoint, session: null)]);
      expect(overview.generatedAt, DateTime.utc(2026, 9, 30, 12));
      expect(overview.automation.scheduler, SchedulerState.running);
      expect(overview.automation.mode, AutomationMode.normal);
      expect(overview.automation.eligible, 2);
      expect(overview.automation.configured, 3);
      expect(overview.counts, {
        ...fixture['counts'] as Map<String, dynamic>,
        'split': 0,
        'waiting': 0,
        'deferred': 0,
      });
    });
  }

  test('unknown automation does not discard the observation or imply zero', () async {
    for (final automation in [
      null,
      'new shape',
      {'runtime': false, 'configured_scopes': '4', 'intake_eligible_scopes': -1},
      {
        'runtime': {'scheduler_state': true, 'mode': 'resuming'},
        'enabled_scopes': 3,
      },
    ]) {
      final fixture = _fixture('v1')..remove('automation');
      if (automation != null) fixture['automation'] = automation;
      final client = FactoryClient(transport: _RecordingTransport(_json(fixture)));
      addTearDown(client.close);
      final observation = await client.overview(origin);
      expect(observation.counts['total'], fixture['counts']['total']);
      expect(observation.automation.scheduler, SchedulerState.unknown);
      expect(observation.automation.mode, AutomationMode.unknown);
      expect(observation.automation.configured, isNull);
      expect(observation.automation.eligible, isNull);
    }
  });

  test('contradictory eligibility is unknown without losing independent facts', () async {
    for (final (state, mode, eligible) in [
      ('running', 'normal', 4),
      ('stopped', 'normal', 1),
      ('running', 'recovery_only', 1),
    ]) {
      final fixture = _fixture('v1');
      fixture['automation'] = {
        'runtime': {'scheduler_state': state, 'mode': mode},
        'configured_scopes': 3,
        'intake_eligible_scopes': eligible,
      };
      final client = FactoryClient(transport: _RecordingTransport(_json(fixture)));
      addTearDown(client.close);
      final automation = (await client.overview(origin)).automation;
      expect(automation.configured, 3);
      expect(automation.eligible, isNull);
    }
  });

  test(
    'consults the one source on every read, including public reads',
    () async {
      final consulted = <Uri>[];
      final transport = _RecordingTransport(_json(_fixture('v1-p04')));
      final client = FactoryClient(
        transport: transport,
        credentialSource: (origin) async {
          consulted.add(origin);
          return consulted.length == 1 ? null : PhoneSession(origin, marker);
        },
      );
      addTearDown(client.close);

      await client.overview(origin);
      await client.overview(origin);

      expect(consulted, [origin, origin]);
      expect(transport.requests, [
        (uri: endpoint, session: null),
        (uri: endpoint, session: marker),
      ]);
    },
  );

  test(
    'refuses cleartext outside exact debug loopback before transport',
    () async {
      for (final credential in [null, marker]) {
        final consulted = <Uri>[];
        final transport = _RecordingTransport(const FactoryResponse(401, []));
        final client = FactoryClient(
          transport: transport,
          credentialSource: (origin) {
            consulted.add(origin);
            return credential == null ? null : PhoneSession(origin, credential);
          },
        );
        addTearDown(client.close);
        final origins = [
          for (final host in [
            'factory.example',
            '10.0.2.2',
            'localhost',
            'localhost.',
            '127.0.0.1.example',
            '127.0.0.1.',
            '127.0.0.2',
            '127.1',
            '127.0.0.01',
            '0177.0.0.1',
            '2130706433',
            '0x7f000001',
            '[::1]',
            '[::ffff:127.0.0.1]',
          ])
            Uri.parse('http://$host:8000'),
        ];
        for (final origin in origins) {
          await expectLater(
            client.overview(origin),
            throwsA(isA<FactoryReadException>()),
          );
        }
        expect(consulted, isEmpty);
        expect(transport.requests, isEmpty);
      }
    },
  );

  test(
    'debug loopback sends supplied credential only on the overview GET',
    () async {
      final loopback = Uri.parse('http://127.0.0.1:8000');
      final transport = _RecordingTransport(_json(_fixture('v1-p04')));
      final client = FactoryClient(
        transport: transport,
        credentialSource: (_) => PhoneSession(loopback, marker),
      );
      addTearDown(client.close);

      await client.overview(loopback);

      expect(transport.requests, [
        (
          uri: loopback.resolve('/api/v1/factory/overview'),
          session: marker,
        ),
      ]);
    },
  );

  test(
    'origin parsing allows only an HTTP(S) authority and optional root slash',
    () {
      expect(FactoryClient.parseOrigin(' $origin/ '), origin);
      expect(FactoryClient.parseOrigin('https://[::1]:8443/').host, '::1');
      for (final raw in [
        '',
        'factory.example',
        '//factory.example',
        'file:///local',
        'https://',
        'https://user:secret@factory.example',
        'https://@factory.example',
        '$origin/path',
        '$origin/foo/..',
        '$origin//',
        '$origin/?a=secret',
        '$origin?',
        '$origin/#secret',
        '$origin#',
        'https://%31%32%37.0.0.1',
        'https://factory.example\\path',
        'https://factory.example:0',
        'https://factory.example:65536',
        'https://factory.example:',
      ]) {
        expect(
          () => FactoryClient.parseOrigin(raw),
          throwsA(
            isA<FormatException>().having(
              (e) => e.toString(),
              'safe explanation',
              isNot(contains('secret')),
            ),
          ),
          reason: 'Rejected origin must not be echoed in the exception',
        );
      }
    },
  );

  test(
    'preconstructed URIs and invalid header values cannot bypass preflight',
    () async {
      final transport = _RecordingTransport(const FactoryResponse(200, []));
      final consulted = <Uri>[];
      final client = FactoryClient(
        transport: transport,
        credentialSource: (origin) {
          consulted.add(origin);
          return PhoneSession(origin, 'test\r\nX-Invalid: test');
        },
      );
      addTearDown(client.close);
      for (final uri in [
        origin,
        Uri.parse('https://user:secret@factory.example'),
      ]) {
        await expectLater(
          client.overview(uri),
          throwsA(isA<FactoryReadException>()),
        );
      }
      expect(consulted, [origin]);
      expect(transport.requests, isEmpty);
    },
  );

  test('recognizes 401 without leaking the body or credential', () async {
    final transport = _RecordingTransport(
      FactoryResponse(401, utf8.encode('private details')),
    );
    final client = FactoryClient(
      transport: transport,
      credentialSource: (_) => PhoneSession(origin, marker),
    );
    addTearDown(client.close);
    await expectLater(
      client.overview(origin),
      throwsA(
        isA<SignInRequired>().having(
          (e) => e.toString(),
          'message',
          'Sign-in required.',
        ),
      ),
    );
  });

  test(
    'does not follow a real redirect or forward credentials to its target',
    () async {
      final destination = await HttpServer.bind(
        InternetAddress.loopbackIPv4,
        0,
      );
      addTearDown(() => destination.close(force: true));
      var forwarded = 0;
      destination.listen((request) {
        forwarded++;
        request.response.add(_json(_fixture('v1')).body);
        unawaited(request.response.close());
      });
      final source = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => source.close(force: true));
      final incoming = <({String method, String path, String? auth})>[];
      source.listen((request) {
        incoming.add((
          method: request.method,
          path: request.uri.path,
          auth: request.headers.value('X-Synth-City-User-Session'),
        ));
        request.response.statusCode = HttpStatus.temporaryRedirect;
        request.response.headers.set(
          HttpHeaders.locationHeader,
          'http://127.0.0.1:${destination.port}/redirect',
        );
        unawaited(request.response.close());
      });
      final client = FactoryClient(credentialSource: (uri) => PhoneSession(uri, marker));
      addTearDown(client.close);
      await expectLater(
        client.overview(Uri.parse('http://127.0.0.1:${source.port}')),
        throwsA(isA<FactoryReadException>()),
      );
      expect(incoming, [
        (method: 'GET', path: '/api/v1/factory/overview', auth: marker),
      ]);
      expect(forwarded, 0);
    },
  );

  test(
    'requests identity encoding and refuses unsolicited compression',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final body = gzip.encode(_json(_fixture('v1')).body);
      final requestedEncodings = <String?>[];
      server.listen((request) {
        requestedEncodings.add(
          request.headers.value(HttpHeaders.acceptEncodingHeader),
        );
        request.response.headers.set(HttpHeaders.contentEncodingHeader, 'gzip');
        request.response.contentLength = body.length;
        request.response.add(body);
        unawaited(request.response.close());
      });
      final client = FactoryClient();
      addTearDown(client.close);
      await expectLater(
        client.overview(Uri.parse('http://127.0.0.1:${server.port}')),
        throwsA(isA<FactoryReadException>()),
      );
      expect(requestedEncodings, ['identity']);
    },
  );

  test(
    'reads a chunked fixture but rejects an oversized valid chunked body',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final body = _json(_fixture('v1-p04')).body;
      var reads = 0;
      server.listen((request) {
        request.response.headers.chunkedTransferEncoding = true;
        request.response.add(body);
        if (++reads == 2) {
          // Trailing JSON whitespace: valid JSON if the byte cap is lost.
          final padding = Uint8List(1024 * 1024);
          request.response.add(padding..fillRange(0, padding.length, 32));
        }
        unawaited(request.response.close());
      });
      final client = FactoryClient();
      addTearDown(client.close);
      final local = Uri.parse('http://127.0.0.1:${server.port}');
      expect((await client.overview(local)).counts['attention'], 24);
      await expectLater(
        client.overview(local),
        throwsA(isA<FactoryReadException>()),
      );
      expect(reads, 2);
    },
  );

  test(
    'ignores additive data; preserves supplied split and waiting counts',
    () async {
      final fixture = _fixture('v1-p04');
      final counts = fixture['counts'] as Map<String, dynamic>;
      counts.addAll({
        'waiting': 13,
        'split': 2,
        'total': 147,
        'future': {'new': true},
      });
      fixture['future_data'] = ['unmodeled'];
      fixture.remove('reminder_attention');
      fixture.remove('reminder_attention_complete');
      final client = FactoryClient(
        transport: _RecordingTransport(_json(fixture)),
      );
      addTearDown(client.close);

      final overview = await client.overview(origin);

      expect(overview.counts['waiting'], 13);
      expect(overview.counts['split'], 2);
      expect(overview.counts['total'], 147);
      expect(overview.counts.containsKey('future'), isFalse);
    },
  );

  test(
    'rejects incompatible, incomplete and malformed observations safely',
    () async {
      final fixture = _fixture('v1-p04');
      final counts = fixture['counts'] as Map<String, dynamic>;
      for (final response in [
        _json(null),
        _json([]),
        _json({...fixture}..remove('schema_version')),
        for (final version in [2, '1', 1.0])
          _json({...fixture, 'schema_version': version}),
        for (final time in [
          null,
          'secret',
          '2026-09-30T12:00:00',
          '2026-02-31T12:00:00Z',
        ])
          _json({...fixture, 'generated_at': time}),
        _json({...fixture}..remove('counts')),
        _json({
          ...fixture,
          'counts': {...counts}..remove('attention'),
        }),
        for (final invalid in [
          {'active': -1},
          {'total': 4.0},
          {'queued': 'secret'},
          {'split': null},
        ])
          _json({
            ...fixture,
            'counts': {...counts, ...invalid},
          }),
        FactoryResponse(200, utf8.encode('{secret')),
        const FactoryResponse(200, [0xff]),
        FactoryResponse(503, utf8.encode('secret')),
      ]) {
        final client = FactoryClient(transport: _RecordingTransport(response));
        addTearDown(client.close);
        await expectLater(
          client.overview(origin),
          throwsA(
            isA<FactoryReadException>().having(
              (e) => e.toString(),
              'message',
              'Factory read unavailable.',
            ),
          ),
        );
      }
    },
  );

  test(
    'closing during credential lookup disposes transport and prevents the GET',
    () async {
      final started = Completer<void>();
      final credential = Completer<PhoneSession?>();
      final transport = _RecordingTransport(_json(_fixture('v1')));
      final client = FactoryClient(
        transport: transport,
        credentialSource: (_) {
          started.complete();
          return credential.future;
        },
      );
      final read = client.overview(origin);
      await started.future;
      client.close();
      credential.complete(PhoneSession(origin, marker));
      await expectLater(read, throwsA(isA<FactoryReadException>()));
      expect(transport.closed, isTrue);
      expect(transport.requests, isEmpty);
    },
  );
}
