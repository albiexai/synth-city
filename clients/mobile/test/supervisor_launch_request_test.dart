import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/supervisor_launch_words.dart';

Map<String, Object?> _session(int id, {Map<String, Object?> more = const {}}) =>
    {
      'id': id,
      'actor_id': 4,
      'preset_id': 2,
      'provider': 'claude-code',
      'state': 'stopped',
      'my_role': 'type',
      ...more,
    };

/// A stand-in controller for the launch requests.
class _Factory implements FactoryTransport {
  var sessions = <Map<String, Object?>>[_session(8)];
  // Null: no answer comes.
  (int, String)? answer = (201, '{"state":"starting"}');
  int failReadsFrom = 99; // The number of the first list read that fails.
  int reads = 0;
  final posts = <Map<String, Object?>>[];

  /// What the list gains when a POST arrives.
  var created = <Map<String, Object?>>[];

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    FactoryResponse reply(Object? body, [int status = 200]) =>
        FactoryResponse(status, utf8.encode(jsonEncode(body)));
    if (post != null) {
      posts.add(post);
      sessions = [...created, ...sessions];
      final (status, body) = answer ?? (throw TimeoutException('post'));
      return FactoryResponse(status, utf8.encode(body));
    }
    return switch (uri.path.replaceFirst('/api/v1/', '')) {
      'auth/me' => reply({
        'directed_preset_ids': [2, 7],
      }),
      'agent-teams/presets/2/github-scopes' => reply({
        'scopes': [
          {'id': 5, 'preset_id': 2, 'repo_owner': 'octo', 'repo_name': 'app'},
          {'id': 6, 'preset_id': 3, 'repo_owner': 'octo', 'repo_name': 'other'},
        ],
      }),
      'supervisor-sessions/launch-options' => reply({
        'default_model': 'opus',
        'default_effort': null,
        'team_models': [
          for (final (model, selectable) in [('sonnet', true), ('odd', false)])
            {'model': model, 'slot_names': [], 'selectable': selectable},
        ],
        'permission_modes': ['unattended', 'full_access'],
        'efforts': ['low'],
      }),
      'supervisor-sessions' =>
        ++reads >= failReadsFrom ? reply({}, 500) : reply(sessions),
      _ => reply({}, 404),
    };
  }

  @override
  void close() {}

  late final client = FactoryClient(
    transport: this,
    credentialSource: (at) => PhoneSession(at, 'fake-phone-session'),
  );

  Future<SupervisorStart> launch({
    SupervisorMark? pending,
    int? oldActor,
    bool confirmed = false,
  }) => client.launchSupervisor(
    _origin,
    (
      team: 2,
      scope: 5,
      provider: 'claude-code',
      model: null,
      effort: 'low',
      mode: 'ask',
    ),
    confirmExternalStopped: confirmed,
    pending: pending,
    oldActor: oldActor,
  );
}

final _origin = Uri.parse('http://127.0.0.1:8000');
const SupervisorMark _mark = (after: 8, team: 2, provider: 'claude-code');

List<int> _ids(SupervisorStart result) => [
  for (final session in (result as SupervisorLookedUp).found!) session.id,
];

void main() {
  test('reads the directed teams, repositories and choices', () async {
    final factory = _Factory();
    expect(await factory.client.directedTeams(_origin), {2, 7});
    final repository = (await factory.client.teamRepositories(
      _origin,
      2,
    )).single;
    expect((repository.id, repository.name), (5, 'octo/app'));
    final options = await factory.client.launchOptions(
      _origin,
      2,
      'claude-code',
    );
    expect(options.defaultModel, 'opus');
    expect(options.defaultEffort, null);
    expect(options.models, ['sonnet']);
    expect(options.permissionModes, ['unattended', 'full_access']);
    expect(options.efforts, ['low']);
  });

  test('reads the scope and mode of a session, if it has them', () async {
    final factory = _Factory()
      ..sessions = [
        _session(9, more: {'scope_id': 5, 'permission_mode': 'ask'}),
        _session(8), // An older controller.
      ];
    final [newer, older] = await factory.client.supervisorSessions(_origin);
    expect((newer.scopeId, newer.permissionMode), (5, 'ask'));
    expect((older.scopeId, older.permissionMode), (null, null));
  });

  test('sends the choices and gives the answered state', () async {
    final factory = _Factory();
    final result = await factory.launch();
    expect((result as SupervisorStarted).state, SupervisorState.starting);
    await factory.launch(confirmed: true);
    expect(factory.posts.first, {
      'preset_id': 2,
      'scope_id': 5,
      'provider': 'claude-code',
      'model': null,
      'effort': 'low',
      'permission_mode': 'ask',
    });
    expect(factory.posts.last['confirm_external_stopped'], true);
  });

  test('a failed first read sends nothing', () async {
    final factory = _Factory()..failReadsFrom = 1;
    expect(await factory.launch(), isA<SupervisorNotSent>());
    final late = await factory.launch(pending: _mark);
    expect((late as SupervisorLookedUp).found, null);
    expect(factory.posts, isEmpty);
  });

  test('an unclear answer is looked up: none, one, two', () async {
    for (final (answer, created, ids)
        in <((int, String)?, List<int>, List<int>)>[
          (null, [], []),
          (null, [10], [10]),
          ((500, ''), [11, 10], [11, 10]),
          ((200, '{}'), [10], [10]),
          ((409, '{"detail":"supervisor_launch_unconfirmed"}'), [10], [10]),
        ]) {
      final factory = _Factory()
        ..answer = answer
        ..created = [for (final id in created) _session(id)];
      final result = await factory.launch();
      expect(_ids(result), ids, reason: '$answer');
      expect((result as SupervisorLookedUp).mark, _mark);
      expect(factory.posts.length, 1);
    }
  });

  test('only a newer own session of the team and harness matches', () async {
    for (final other in [
      {'my_role': 'watch'}, // Another owner.
      {'preset_id': 3},
      {'provider': 'codex-cli'},
      {'id': 7}, // Older than the launch.
    ]) {
      final factory = _Factory()
        ..answer = null
        ..created = [_session(10, more: other)];
      expect(_ids(await factory.launch()), isEmpty, reason: '$other');
    }
  });

  test('a late match is shown and nothing is sent again', () async {
    final factory = _Factory()..sessions = [_session(10), _session(8)];
    expect(_ids(await factory.launch(pending: _mark)), [10]);
    expect(factory.posts, isEmpty);
    expect(_ids(await factory.client.lookForLaunch(_origin, _mark)), [10]);
    // No match yet: the launch goes out again.
    factory.sessions = [_session(8)];
    expect(await factory.launch(pending: _mark), isA<SupervisorStarted>());
    expect(factory.posts.length, 1);
  });

  test('a list that cannot be read after the launch is told', () async {
    final factory = _Factory()
      ..answer = null
      ..failReadsFrom = 2;
    final result = await factory.launch();
    expect((result as SupervisorLookedUp).found, null);
  });

  test('an active old session keeps the launch off', () async {
    for (final state in ['starting', 'running', 'stopping']) {
      final factory = _Factory()
        ..sessions = [
          _session(8, more: {'state': state}),
        ];
      expect(await factory.launch(oldActor: 4), isA<SupervisorOldActive>());
      expect(factory.posts, isEmpty, reason: state);
    }
    final stopped = _Factory();
    expect(await stopped.launch(oldActor: 4), isA<SupervisorStarted>());
  });

  test('a refusal keeps the code and the failed step', () async {
    final factory = _Factory()
      ..answer = (
        409,
        '{"detail":"supervisor_launch_failed","failure_code":"trust"}',
      );
    final result = await factory.launch() as SupervisorStartRefused;
    expect((result.code, result.step), ('supervisor_launch_failed', 'trust'));
    factory.answer = (403, '{"detail":"supervisor_control_required"}');
    await expectLater(factory.launch(), throwsA(isA<ReadForbidden>()));
  });

  test('a request that never left is not looked up', () async {
    var credentials = 0;
    final factory = _Factory();
    final client = FactoryClient(
      transport: factory,
      // The list read has its sign-in. The POST does not get one.
      credentialSource: (at) => ++credentials > 1
          ? throw TimeoutException('gone')
          : PhoneSession(at, 'fake-phone-session'),
    );
    await expectLater(
      client.launchSupervisor(_origin, (
        team: 2,
        scope: 5,
        provider: 'claude-code',
        model: null,
        effort: null,
        mode: 'ask',
      )),
      throwsA(isA<FactoryReadException>()),
    );
    expect(factory.posts, isEmpty);
    expect(factory.reads, 1);
  });

  test('the words never offer full access or repeat server text', () {
    expect(permissionModeWords.keys, ['unattended', 'ask']);
    expect(
      launchRefusalText('supervisor_launch_failed', 'supervisor_trust_busy'),
      startsWith('Claude Code agents are running'),
    );
    expect(
      launchRefusalText('supervisor_launch_failed', 'new_step'),
      startsWith('The Supervisor did not start.'),
    );
    expect(
      launchRefusalText('new_code'),
      'The controller refused the request · new_code',
    );
    expect(launchRefusalText(null), 'The controller refused the request.');
    expect(
      launchStateText(SupervisorState.starting),
      'Your Supervisor is starting. It is not running yet.',
    );
    expect(
      launchLookupText(const []),
      'The factory has not confirmed the launch.',
    );
    expect(launchLookupText(null), contains('cannot be read'));
  });
}
