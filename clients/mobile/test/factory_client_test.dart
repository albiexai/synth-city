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

Map<String, Object?> _supervisor(int id, {int actor = 4, String state = 'running'}) =>
    {'id': id, 'actor_id': actor, 'preset_id': 2, 'state': state, 'my_role': 'type'};

/// Keeps each request. A POST gets [posted], or no answer when that is null.
final class _Changes implements FactoryTransport {
  final posts = <({String path, Map<String, Object?> body})>[];
  int reads = 0;
  FactoryResponse? posted;
  List<Object?>? rows = [];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (post == null) {
      reads++;
      return rows == null ? throw TimeoutException('read') : _json(rows);
    }
    posts.add((path: uri.path, body: post));
    return posted ?? (throw TimeoutException('post'));
  }

  @override
  void close() {}
}

void _supervisorChanges() {
  final origin = Uri.parse('http://127.0.0.1:8000');
  late _Changes wire;
  late FactoryClient client;
  late SupervisorSession old;

  setUp(() async {
    wire = _Changes()..rows = [_supervisor(7)];
    client = FactoryClient(
      transport: wire,
      credentialSource: (at) => PhoneSession(at, 'fake-phone-session'),
    );
    addTearDown(client.close);
    [old] = await client.supervisorSessions(origin);
    wire.reads = 0;
  });

  test('only the three paths can be posted', () async {
    wire.posted = _json({});
    for (final action in SupervisorPost.values) {
      await client.postSupervisor(origin, action, id: 7);
    }
    expect(wire.posts.map((p) => p.path), [
      '/api/v1/supervisor-sessions',
      '/api/v1/supervisor-sessions/7/stop',
      '/api/v1/supervisor-sessions/7/restart',
    ]);
    await expectLater(
      client.postSupervisor(origin, SupervisorPost.stop, id: 0),
      throwsA(isA<FactoryReadException>()),
    );
    expect(wire.posts, hasLength(3));
  });

  test('a 200 says only what its state says', () async {
    for (final (stop, body, said) in [
      (true, '{"state":"stopped"}', SupervisorState.stopped),
      (true, '{"state":"stopping"}', SupervisorState.stopping),
      (true, '{"state":"running"}', null),
      (true, '{}', null),
      (true, 'not json', null),
      (false, '{"state":"running"}', SupervisorState.running),
      (false, '{"state":"stopping"}', null),
    ]) {
      wire.posted = FactoryResponse(HttpStatus.ok, utf8.encode(body));
      final result = stop
          ? await client.stopSupervisor(origin, old)
          : await client.restartSupervisor(origin, old, resume: false);
      final claimed = result is SupervisorChanged ? result.state : null;
      expect(claimed, said, reason: '$stop $body');
      if (said == null) expect(result, isA<SupervisorUnconfirmed>());
    }
  });

  test('a stop and a restart say what they ask', () async {
    wire.posted = _json({'state': 'stopped'});
    expect(await client.stopSupervisor(origin, old), isA<SupervisorChanged>());
    await client.restartSupervisor(origin, old, resume: true);
    await client.restartSupervisor(origin, old, resume: false);
    expect(wire.posts.map((p) => p.body), [
      <String, Object?>{},
      {'mode': 'resume'},
      {'mode': 'plain'},
    ]);
  });

  test('a timeout reads and does not post again', () async {
    final result = await client.stopSupervisor(origin, old);
    expect((result as SupervisorUnconfirmed).found?.id, 7);
    expect(wire.posts, hasLength(1));
    expect(wire.reads, 1);

    wire.rows = null;
    final blind = await client.stopSupervisor(origin, old);
    expect((blind as SupervisorUnconfirmed).found, isNull);
  });

  test('a timeout after the server committed finds the new session', () async {
    // Newest first: another Supervisor, then this one's new and old sessions.
    wire.rows = [_supervisor(10, actor: 5), _supervisor(9), _supervisor(7, state: 'stopped')];
    final result = await client.restartSupervisor(origin, old, resume: false);
    expect((result as SupervisorUnconfirmed).found?.id, 9);
  });

  test('a server error is not an answer, and another refusal is', () async {
    wire.posted = const FactoryResponse(HttpStatus.badGateway, []);
    expect(await client.stopSupervisor(origin, old), isA<SupervisorUnconfirmed>());
    wire.posted = const FactoryResponse(HttpStatus.notFound, []);
    expect(await client.stopSupervisor(origin, old), isA<SupervisorRefused>());
  });

  test('a request that was not sent is not looked up', () async {
    client = FactoryClient(
      transport: wire,
      credentialSource: (_) => throw const FileSystemException('store'),
    );
    addTearDown(client.close);
    await expectLater(client.stopSupervisor(origin, old), throwsA(isA<FactoryReadException>()));
    expect(wire.posts, isEmpty);
    expect(wire.reads, 0);
  });

  test('reads what a restart can do', () async {
    wire.rows = [
      {..._supervisor(7), 'can_restart': true, 'can_resume': true},
      _supervisor(6),
    ];
    final [newer, older] = await client.supervisorSessions(origin);
    expect((newer.canRestart, newer.canResume), (true, true));
    expect((older.canRestart, older.canResume), (false, false));
  });

  for (final (name, status, body, check) in [
    ('a 201 body is read', HttpStatus.created, '{"id":9}',
        (FactoryResponse r) => expect(utf8.decode(r.body), '{"id":9}')),
    ('a 409 body names the reason', HttpStatus.conflict, '{"detail":"supervisor_end_unproven"}',
        (FactoryResponse r) => expect(r.detailCode, 'supervisor_end_unproven')),
    ('a 422 body names the reason', HttpStatus.unprocessableEntity, '{"detail":"supervisor_effort_unknown"}',
        (FactoryResponse r) => expect(r.detailCode, 'supervisor_effort_unknown')),
    ('an oversized refusal is ignored', HttpStatus.conflict, '{"detail":"x","pad":"${'x' * 9000}"}',
        (FactoryResponse r) => expect(r.body, isEmpty)),
  ]) {
    test(name, () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      server.listen((request) async {
        await request.drain<void>();
        request.response
          ..statusCode = status
          ..write(body);
        await request.response.close();
      });
      final real = FactoryClient(credentialSource: (at) => PhoneSession(at, 'fake-phone-session'));
      addTearDown(real.close);
      final response = await real.postSupervisor(
        Uri.parse('http://127.0.0.1:${server.port}'),
        SupervisorPost.restart,
        id: 7,
      );
      expect(response.statusCode, status);
      check(response);
    });
  }
}

/// A real local server, so the transport reads the answer.
Future<(HttpServer, Uri, FactoryClient)> _local(
  void Function(HttpRequest request) answer,
) async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  addTearDown(() => server.close(force: true));
  server.listen(answer);
  final client = FactoryClient(
    credentialSource: (at) => PhoneSession(at, 'fake-phone-session'),
  );
  addTearDown(client.close);
  return (server, Uri.parse('http://127.0.0.1:${server.port}'), client);
}

void _transportFaults() {
  test('a 409 on a session read asks for sign-in', () async {
    var padding = '';
    final (_, at, client) = await _local((request) async {
      request.response
        ..statusCode = HttpStatus.conflict
        ..write(
          '{"detail":"supervisor_sessions_require_signin","pad":"$padding"}',
        );
      await request.response.close();
    });
    final reads = [
      () => client.supervisorSessions(at),
      () => client.supervisorSession(at, 7),
      () => client.supervisorTicket(at, 7, purpose: SupervisorPurpose.watch),
    ];
    for (final read in reads) {
      await expectLater(read(), throwsA(isA<SupervisorNeedsSignIn>()));
    }
    padding = 'x' * 9000;
    for (final read in reads) {
      await expectLater(
        read(),
        throwsA(
          allOf(
            isA<FactoryReadException>(),
            isNot(isA<SupervisorNeedsSignIn>()),
          ),
        ),
      );
    }
  });

  test('closing while bodies arrive ends each request', () async {
    final started = <Future<void>>[];
    final (_, at, client) = await _local((request) {
      request.response
        ..contentLength = 100
        ..write('[');
      started.add(request.response.flush());
    });
    final reads = [
      for (var i = 0; i < 3; i++)
        expectLater(
          client.supervisorSessions(at),
          throwsA(isA<FactoryReadException>()),
        ),
    ];
    while (started.length < 3) {
      await Future<void>.delayed(const Duration(milliseconds: 10));
    }
    await Future.wait(started);
    // Let the client read the headers and start on each body.
    await Future<void>.delayed(const Duration(milliseconds: 200));
    client.close();
    await Future.wait(reads).timeout(const Duration(seconds: 3));
  });
}

void main() {
  _supervisorChanges();
  _transportFaults();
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
