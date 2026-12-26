import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

import 'overview_campaign_fixture.dart';

FactoryResponse _json(Object? value) =>
    FactoryResponse(HttpStatus.ok, utf8.encode(jsonEncode(value)));

final class _Transport implements FactoryTransport {
  _Transport(this.reply);

  final FutureOr<FactoryResponse> Function(Uri) reply;
  final calls = <({Uri uri, String? session})>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    calls.add((uri: uri, session: session));
    return reply(uri);
  }

  @override
  void close() {}
}

final _unavailable = throwsA(
  isA<FactoryReadException>().having(
    (error) => error.toString(),
    'redacted message',
    'Factory read unavailable.',
  ),
);

Matcher _limited(DateTime deadline) => throwsA(
  isA<FactoryRateLimited>().having(
    (error) => error.retryAt,
    'deadline',
    deadline,
  ),
);

/// One answer of a v4.7 wire fixture (DP-K1a).
Map<String, dynamic> _v47(String name, String view) {
  final file = File('../../backend/tests/fixtures/v47_wire/$name.json');
  return (jsonDecode(file.readAsStringSync()) as Map<String, dynamic>)[view]
      as Map<String, dynamic>;
}

void main() {
  final origin = Uri.parse('https://factory.example');
  const path = '/api/v1/agent-teams/presets';
  const note = '<a href="https://example.test">**Report**</a>';
  const actor = '[Actor](https://example.test)';
  const bound = {
    'status': 'late',
    'actor_id': 9,
    'address': {
      'actor_id': 9,
      'address': 'external_actor:9',
      'display_name': actor,
    },
    'checked_at': '2026-12-04T08:30:25.123456',
    'next_check_at': '2026-12-04T14:15:01+05:30',
    'grace_seconds': 1800,
    'note': note,
    'attention':
        null, // A quiet team can have a late Supervisor without an alert.
  };
  final epoch = DateTime.utc(2026, 12, 4, 8);

  test('active and finishing campaigns preserve null scope and closed counts', () async {
    var campaign = teamCampaign();
    final client = FactoryClient(transport: _Transport((_) => _json({
      'preset_id': 42,
      'supervisor_observation': bound,
      'campaign': campaign,
    })));
    addTearDown(client.close);
    Future<TeamSummary> read() => client.teamSummary(origin, 42);
    for (final (scope, closed) in [(18, 6), (0, 0), (null, null)]) {
      campaign = teamCampaign(status: 'finishing', done: 0, scope: scope, closed: closed);
      final p = (await read()).activeCampaign!;
      expect((p.done, p.inScope, p.closed), (0, scope, closed));
    }
    campaign = {'campaign_status': 'active', 'done_count': 1};
    final older = (await read()).activeCampaign!;
    expect((older.done, older.inScope, older.closed), (1, null, null));
    for (final status in [null, 'finished', 'future']) {
      campaign = {'campaign_status': status, 'done_count': 99};
      final summary = await read();
      expect(summary.activeCampaign, isNull);
      expect(summary.supervisor?.actorName, actor);
    }
    for (final field in ['done_count', 'in_scope_count', 'closed_without_delivery_count']) {
      campaign = {...teamCampaign(), field: -1};
      await expectLater(read(), _unavailable);
    }
  });

  test('reads raw presets, then only the selected cached summary', () async {
    const roster = {
      'presets': [
        {
          'id': 42,
          'name': 'Team <blue>',
          'autonomy_enabled': false,
          'dispatch_paused': true,
          'description': 'Ship safely',
          'slots': [],
        },
        {'id': 9, 'name': 'Team <blue>'},
      ],
    };
    final transport = _Transport(
      (uri) => _json(
        uri.path == path
            ? roster
            : {
                'preset_id': 42,
                'supervisor':
                    'none', // Legacy field, even when there is a binding.
                'supervisor_observation': bound,
                'future': [null],
              },
      ),
    );
    final consulted = <Uri>[];
    final client = FactoryClient(
      transport: transport,
      credentialSource: (base) {
        consulted.add(base);
        return consulted.length == 1 ? null : PhoneSession(base, 'synthetic');
      },
    );
    addTearDown(client.close);

    final teams = await client.teams(origin);
    expect(teams.map((team) => (team.id, team.name)), [
      (42, 'Team <blue>'),
      (9, 'Team <blue>'),
    ]);
    expect(teams.first.description, 'Ship safely');
    expect(teams.first.autonomyEnabled, isFalse);
    expect(teams.first.dispatchPaused, isTrue);
    expect(teams.first.memberCount, 0);
    expect(teams.last.memberCount, isNull);
    expect(teams.last.autonomyEnabled, isNull);
    expect(teams.last.dispatchPaused, isNull);
    expect(transport.calls, [(uri: origin.resolve(path), session: null)]);
    for (var read = 0; read < 2; read++) {
      final observation = (await client.teamSummary(
        origin,
        teams.first.id,
      )).supervisor!;
      expect(observation.status, 'late');
      expect(observation.overdue, isFalse);
      expect(observation.actorId, 9);
      expect(observation.actorName, actor);
      expect(observation.note, note);
      expect(
        observation.checkedAt,
        DateTime.utc(2026, 12, 4, 8, 30, 25, 123, 456),
      );
      expect(observation.nextCheckAt, DateTime.utc(2026, 12, 4, 8, 45, 1));
    }
    expect(consulted, [origin, origin, origin]);
    expect(transport.calls.skip(1), [
      for (var i = 0; i < 2; i++)
        (
          uri: origin.resolve('$path/42/summary'),
          session: 'synthetic',
        ),
    ]);
  });

  test(
    'distinguishes missing, explicitly unbound and bound without a report',
    () async {
      var data = <String, Object?>{'preset_id': 42, 'supervisor': 'none'};
      final client = FactoryClient(transport: _Transport((_) => _json(data)));
      addTearDown(client.close);
      Future<SupervisorObservation?> observation() async =>
          (await client.teamSummary(origin, 42)).supervisor;
      expect(await observation(), isNull);
      data['supervisor_observation'] = null;
      expect(await observation(), isNull);
      data['supervisor_observation'] = {'status': 'none', 'grace_seconds': 60};
      final unbound = (await observation())!;
      expect(unbound.status, 'none');
      expect(unbound.actorId, isNull);
      data['supervisor_observation'] = {
        'status': 'absent',
        'actor_id': 7,
        'address': {'actor_id': 7, 'display_name': null},
        'checked_at': null,
        'next_check_at': null,
        'note': null,
        'attention': 'Supervisor check-in overdue',
      };
      final absent = (await observation())!;
      expect(absent.status, 'absent');
      expect(absent.actorId, 7);
      expect(absent.actorName, isNull);
      expect(absent.checkedAt, isNull);
      expect(absent.nextCheckAt, isNull);
      expect(absent.note, isNull);
      expect(absent.overdue, isTrue);
      data['supervisor_observation'] = {
        ...bound,
        'status': 'absent',
        'address': null,
      };
      final missed = (await observation())!;
      expect(missed.status, 'absent');
      expect(missed.nextCheckAt, isNotNull);
      expect(missed.actorName, isNull);
      data = {'presets': []};
      expect(await client.teams(origin), isEmpty);
    },
  );

  test(
    'rejects invalid roster and cross-team or contradictory observations',
    () async {
      Object? data;
      final transport = _Transport((_) => _json(data));
      final client = FactoryClient(transport: transport);
      addTearDown(client.close);
      for (final id in [-1, 0]) {
        await expectLater(client.teamSummary(origin, id), _unavailable);
      }
      expect(transport.calls, isEmpty);
      for (final rows in [
        null,
        {},
        [null],
        for (final id in [null, 0, -2, true, '42', 42.0])
          [
            {'id': id, 'name': 'Private'},
          ],
        for (final name in [null, ' \t', false])
          [
            {'id': 42, 'name': name},
          ],
        [
          {'id': 8, 'name': 'A'},
          {'id': 8, 'name': 'B'},
        ],
      ]) {
        data = {'presets': rows};
        await expectLater(client.teams(origin), _unavailable);
      }
      for (final id in [null, 7, true, '42', 42.0]) {
        data = {'preset_id': id, 'supervisor_observation': bound};
        await expectLater(client.teamSummary(origin, 42), _unavailable);
      }
      for (final bad in [
        'Private',
        {},
        {...bound, 'status': 12},
        {...bound, 'attention': true},
        {...bound, 'status': 'offline', 'actor_id': 7},
        {
          ...bound,
          'status': 'healthy',
          'attention': 'new alert',
          'checked_at': null,
        },
        {...bound, 'status': 'none'},
        {'status': 'none', 'note': 'Not associated with a binding'},
        {...bound, 'actor_id': 0},
        {...bound, 'actor_id': null},
        {
          ...bound,
          'address': {'actor_id': 7},
        },
        {
          ...bound,
          'address': {'actor_id': 9.0},
        },
        {
          ...bound,
          'address': {'actor_id': 9, 'display_name': false},
        },
        {...bound, 'checked_at': null},
        {...bound, 'next_check_at': null},
        {...bound, 'checked_at': '2026-02-31T12:00:00'},
        {...bound, 'next_check_at': '2026-12-04T08:45:01+35:00'},
        {...bound, 'note': {}},
      ]) {
        data = {'preset_id': 42, 'supervisor_observation': bad};
        await expectLater(client.teamSummary(origin, 42), _unavailable);
      }
    },
  );

  test('401, scoped 404s and insecure origins stay distinct', () async {
    var status = HttpStatus.unauthorized;
    final transport = _Transport(
      (_) => FactoryResponse(status, utf8.encode('private details')),
    );
    final client = FactoryClient(
      transport: transport,
      credentialSource: (_) => PhoneSession(origin, 'synthetic'),
    );
    addTearDown(client.close);
    final remote = Uri.parse('http://factory.example');
    await expectLater(client.teams(remote), _unavailable);
    await expectLater(client.teamSummary(remote, 42), _unavailable);
    expect(transport.calls, isEmpty);
    Future<WorkPage> work([int? id]) =>
        client.workItems(origin, category: 'all', teamId: id);
    for (final read in [
      () => client.teams(origin),
      () => client.teamSummary(origin, 42),
      () => work(42),
    ]) {
      await expectLater(read(), throwsA(isA<SignInRequired>()));
    }
    status = HttpStatus.notFound;
    await expectLater(
      client.teamSummary(origin, 42),
      throwsA(isA<UnknownTeam>()),
    );
    await expectLater(work(42), throwsA(isA<UnknownTeam>()));
    await expectLater(work(), _unavailable);
    await expectLater(client.teams(origin), _unavailable);
    await expectLater(
      client.workItem(origin, 42),
      throwsA(isA<WorkItemGone>()),
    );
  });

  test(
    'one origin-wide gate covers every read including manual retries',
    () async {
      var now = epoch;
      final deadline = now.add(const Duration(seconds: 45));
      final other = Uri.parse('https://factory.example:8443');
      final alias = Uri.parse('HTTPS://FACTORY.EXAMPLE:443/');
      var response = const FactoryResponse(429, [], retryAfter: ' 45 ');
      final transport = _Transport((_) => response);
      final client = FactoryClient(transport: transport, now: () => now);
      addTearDown(client.close);
      await expectLater(client.teamSummary(alias, 42), _limited(deadline));
      expect(client.retryIn(origin), const Duration(seconds: 45));
      expect(client.retryIn(other), Duration.zero);
      response = _json({'presets': []});
      expect(await client.teams(other), isEmpty);
      now = deadline.subtract(const Duration(microseconds: 1));
      expect(client.retryIn(alias), const Duration(microseconds: 1));
      for (final read in [
        () => client.teams(origin),
        () => client.overview(origin),
        () => client.workItems(origin, category: 'all', teamId: 1),
        () => client.workItem(origin, 1),
        () => client.teamSummary(origin, 9),
      ]) {
        await expectLater(read(), _limited(deadline));
      }
      expect(transport.calls.map((call) => call.uri), [
        origin.resolve('$path/42/summary'),
        other.resolve(path),
      ]);
      now = deadline;
      expect(client.retryIn(alias), Duration.zero);
      expect(await client.teams(alias), isEmpty);
      expect(transport.calls.last.uri, origin.resolve(path));
    },
  );

  test(
    'honors dates and fallback, capping all valid delays at one hour',
    () async {
      final minute = epoch.add(const Duration(minutes: 1));
      final hour = epoch.add(const Duration(hours: 1));
      for (final (header, expected) in <(String?, DateTime)>[
        (null, minute),
        ('', minute),
        ('-1', minute),
        ('3.5', minute),
        ('1, 3', minute),
        ('Fri, 31 Feb 2026 08:02:00 GMT', minute),
        ('0', epoch),
        ('Thu, 03 Dec 2026 08:00:00 GMT', epoch),
        (
          'Fri, 04 Dec 2026 08:02:00 GMT',
          epoch.add(const Duration(minutes: 2)),
        ),
        (
          'Friday, 04-Dec-26 08:02:00 GMT',
          epoch.add(const Duration(minutes: 2)),
        ),
        ('Fri Dec  4 08:02:00 2026', epoch.add(const Duration(minutes: 2))),
        ('3599', epoch.add(const Duration(seconds: 3599))),
        ('3601', hour),
        ('9223372036854775807', hour),
        ('9' * 100, hour),
        ('Fri, 31 Dec 9999 23:59:59 GMT', hour),
      ]) {
        var now = epoch;
        var response = FactoryResponse(429, const [], retryAfter: header);
        final transport = _Transport((_) => response);
        final client = FactoryClient(transport: transport, now: () => now);
        addTearDown(client.close);
        await expectLater(client.teams(origin), _limited(expected));
        expect(client.retryIn(origin), expected.difference(epoch));
        response = _json({'presets': []});
        if (expected.isAfter(epoch)) {
          now = expected.subtract(const Duration(microseconds: 1));
          await expectLater(client.teamSummary(origin, 1), _limited(expected));
          expect(transport.calls, hasLength(1));
        }
        now = expected;
        expect(await client.teams(origin), isEmpty);
      }
    },
  );

  test(
    'out-of-order 429 responses cannot shorten another read’s deadline',
    () async {
      final pending = Completer<FactoryResponse>();
      final started = Completer<void>();
      final transport = _Transport((uri) {
        if (uri.path == path) {
          started.complete();
          return pending.future;
        }
        return const FactoryResponse(429, [], retryAfter: '120');
      });
      final client = FactoryClient(transport: transport, now: () => epoch);
      addTearDown(client.close);
      final deadline = epoch.add(const Duration(minutes: 2));
      final roster = expectLater(client.teams(origin), _limited(deadline));
      await started.future;
      await expectLater(client.teamSummary(origin, 7), _limited(deadline));
      pending.complete(const FactoryResponse(429, [], retryAfter: '5'));
      await roster;
      await expectLater(client.overview(origin), _limited(deadline));
      expect(transport.calls, hasLength(2));
    },
  );

  test(
    'a 429 received during credential lookup prevents its pending GET',
    () async {
      final started = Completer<void>();
      final credential = Completer<PhoneSession?>();
      final transport = _Transport(
        (_) => const FactoryResponse(429, [], retryAfter: '10'),
      );
      final client = FactoryClient(
        transport: transport,
        now: () => epoch,
        credentialSource: (_) {
          if (started.isCompleted) return null;
          started.complete();
          return credential.future;
        },
      );
      addTearDown(client.close);
      final deadline = epoch.add(const Duration(seconds: 10));
      final pending = expectLater(client.teams(origin), _limited(deadline));
      await started.future;
      await expectLater(client.teamSummary(origin, 7), _limited(deadline));
      credential.complete(PhoneSession(origin, 'synthetic'));
      await pending;
      expect(transport.calls, [
        (uri: origin.resolve('$path/7/summary'), session: null),
      ]);
    },
  );

  test('real HTTP 429 honors the response header, never the body', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    addTearDown(() => server.close(force: true));
    final requests = <({String method, String target, String? auth})>[];
    var now = epoch;
    final deadline = epoch.add(const Duration(minutes: 3));
    server.listen((request) {
      requests.add((
        method: request.method,
        target: request.uri.toString(),
        auth: request.headers.value(HttpHeaders.authorizationHeader),
      ));
      if (requests.length == 1) {
        request.response.statusCode = HttpStatus.tooManyRequests;
        request.response.headers.set('retry-after', HttpDate.format(deadline));
        request.response.write('private details, not a deadline');
      } else if (requests.length == 2) {
        request.response.statusCode = HttpStatus.tooManyRequests;
        // Conflicting wire values must not abolish backoff or choose one.
        request.response.headers.add('retry-after', '1');
        request.response.headers.add('retry-after', '2');
      } else {
        request.response.write('{"presets":[]}');
      }
      unawaited(request.response.close());
    });
    final client = FactoryClient(now: () => now);
    addTearDown(client.close);
    final loopback = Uri.parse('http://127.0.0.1:${server.port}');
    await expectLater(client.teamSummary(loopback, 8), _limited(deadline));
    now = deadline.subtract(const Duration(milliseconds: 1));
    await expectLater(client.teams(loopback), _limited(deadline));
    now = deadline;
    final fallback = deadline.add(const Duration(minutes: 1));
    await expectLater(client.teams(loopback), _limited(fallback));
    now = fallback.subtract(const Duration(milliseconds: 1));
    await expectLater(client.teams(loopback), _limited(fallback));
    now = fallback;
    expect(await client.teams(loopback), isEmpty);
    expect(requests, [
      (method: 'GET', target: '$path/8/summary', auth: null),
      (method: 'GET', target: path, auth: null),
      (method: 'GET', target: path, auth: null),
    ]);
  });

  test('reads the team counts of the v4.7 summaries', () async {
    // Done, in scope and closed without delivery. A null count is unknown.
    for (final MapEntry(key: name, value: want) in {
      'unread_repository': (0, null, null),
      'before_first_reading': (0, null, null),
      'finished_with_uncertain': (2, 2, 0),
      'held_item': (0, 2, 0),
      'not_started_with_reason': (0, 2, 0),
      'dependency_problems': (0, 2, 0),
      'deliveries': (3, 4, 0),
      'deliveries_without_start': null, // no active campaign
    }.entries) {
      final body = _v47(name, 'summary');
      final client = FactoryClient(transport: _Transport((_) => _json(body)));
      addTearDown(client.close);

      final summary = await client.teamSummary(origin, body['preset_id'] as int);
      final campaign = summary.activeCampaign;
      expect(
        campaign == null
            ? null
            : (campaign.done, campaign.inScope, campaign.closed),
        want,
        reason: name,
      );
    }
  });
}
