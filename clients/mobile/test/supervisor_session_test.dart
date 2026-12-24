import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

const _session = 'synthetic-phone-session';
final _origin = Uri.parse('https://controller.invalid');

Map<String, Object?> _row([Map<String, Object?> changes = const {}]) => {
  'id': 7,
  'actor_id': 3,
  'preset_id': 2,
  'provider': 'claude-code',
  'model': 'example-model',
  'effort': null,
  'state': 'running',
  'end_reason': null,
  'my_role': 'type',
  ...changes,
};

/// Records each read and answers it. A write fails the test.
final class _Controller implements FactoryTransport {
  final uris = <Uri>[];
  final sessions = <String?>[];
  int status = 200;
  Object? Function(Uri uri) body = (_) => null;

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    expect(post, isNull);
    uris.add(uri);
    sessions.add(session);
    return FactoryResponse(status, utf8.encode(jsonEncode(body(uri))));
  }

  @override
  void close() {}
}

void main() {
  late _Controller controller;
  late FactoryClient client;
  Future<TerminalTicket> ticket(SupervisorPurpose purpose) =>
      client.supervisorTicket(_origin, 7, purpose: purpose);

  setUp(() {
    controller = _Controller();
    client = FactoryClient(
      transport: controller,
      credentialSource: (origin) => PhoneSession(origin, _session),
    );
    addTearDown(client.close);
  });

  test('reads each session state', () async {
    const states = [
      'starting',
      'running',
      'stopping',
      'stopped',
      'lost',
      'failed',
    ];
    controller.body = (uri) => uri.path.endsWith('/7')
        ? _row({
            'waiting_input': {
              'reason': 'question',
              'since': '2026-12-23T10:00:00',
            },
          })
        : [
            for (final state in states) _row({'state': state}),
          ];

    final listed = await client.supervisorSessions(_origin);
    final one = await client.supervisorSession(_origin, 7);

    expect(listed.map((s) => s.state.name), states);
    expect(one.role, SupervisorRole.type);
    expect(one.waitingSince, DateTime.utc(2026, 12, 23, 10));
    expect(one.waitingReason, 'question');
    expect(listed.first.waitingSince, isNull);
    expect(controller.uris.map((u) => u.path), [
      '/api/v1/supervisor-sessions',
      '/api/v1/supervisor-sessions/7',
    ]);
    expect(controller.sessions, [_session, _session]);
  });

  test('an unknown state is shown as unknown', () async {
    controller.body = (_) => [
      _row({'state': 'hibernating', 'my_role': 'own'}),
    ];

    final [session] = await client.supervisorSessions(_origin);

    expect(session.state, SupervisorState.unknown);
    // A role this app does not know never allows typing.
    expect(session.role, SupervisorRole.watch);
  });

  test('a ticket is read for one purpose', () async {
    controller.body = (_) => {'token': 'grant-1'};

    final watch = await ticket(SupervisorPurpose.watch);
    await ticket(SupervisorPurpose.type);

    expect(watch.protocol, 'deck-terminal.grant-1');
    expect(controller.uris.map((u) => '${u.path}?${u.query}'), [
      for (final purpose in ['watch', 'type'])
        '/api/v1/supervisor-sessions/7/terminal-ticket?purpose=$purpose',
    ]);
  });

  test('refuses an answer that it cannot trust', () async {
    final refused = throwsA(isA<FactoryReadException>());
    controller.body = (_) => {'token': 'two words'};
    await expectLater(ticket(SupervisorPurpose.watch), refused);
    controller.body = (_) => _row({'id': 8});
    await expectLater(client.supervisorSession(_origin, 7), refused);
  });

  test('a missing session and a refused ticket say why', () async {
    controller.status = 404;
    await expectLater(
      client.supervisorSession(_origin, 7),
      throwsA(isA<SupervisorSessionGone>()),
    );

    controller
      ..status = 403
      ..body = (_) => {'detail': 'read_only_session'};
    await expectLater(
      ticket(SupervisorPurpose.type),
      throwsA(
        isA<ReadForbidden>().having((e) => e.code, 'code', 'read_only_session'),
      ),
    );
  });

  test('a controller without sign-in says so on all three reads', () async {
    controller.status = 409;
    controller.body = (_) => {'detail': 'supervisor_sessions_require_signin'};
    final refused = throwsA(isA<SupervisorNeedsSignIn>());

    await expectLater(client.supervisorSessions(_origin), refused);
    await expectLater(client.supervisorSession(_origin, 7), refused);
    await expectLater(ticket(SupervisorPurpose.watch), refused);

    // Another code, or the same code with another status, is a general error.
    final general = throwsA(
      allOf(isA<FactoryReadException>(), isNot(isA<SupervisorNeedsSignIn>())),
    );
    controller.status = 503;
    await expectLater(client.supervisorSessions(_origin), general);
    controller.status = 409;
    controller.body = (_) => {'detail': 'another_conflict'};
    await expectLater(client.supervisorSessions(_origin), general);
  });

  final own = _row({'id': 7});
  final watched = _row({'id': 8, 'my_role': 'watch'});
  final ended = _row({'id': 6, 'state': 'stopped'});
  final otherTeam = _row({'id': 9, 'preset_id': 5});
  for (final (name, rows, chosen) in [
    ('the own running session', [otherTeam, watched, own, ended], 7),
    ('then a watched running session', [otherTeam, ended, watched], 8),
    (
      'then the own ended session',
      [
        otherTeam,
        _row({'id': 5, 'state': 'stopped', 'my_role': 'watch'}),
        ended,
      ],
      6,
    ),
    ('or nothing', [otherTeam], null),
  ]) {
    test('the team shows $name', () async {
      controller.body = (uri) => uri.path.endsWith('sessions')
          ? rows
          : rows.firstWhere((r) => uri.path.endsWith('/${r['id']}'));

      final session = await client.teamSupervisor(_origin, 2);

      expect(session?.id, chosen);
      expect(controller.uris, hasLength(chosen == null ? 1 : 2));
    });
  }
}
