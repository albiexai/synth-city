import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/supervisor_actions.dart';
import 'package:synth_mobile/supervisor_card.dart';
import 'package:synth_mobile/supervisor_launch.dart';
import 'package:synth_mobile/supervisor_launch_words.dart';

import 'golden_fonts.dart';

Map<String, Object?> _session(int id, {Map<String, Object?> more = const {}}) =>
    {
      'id': id,
      'actor_id': 4,
      'preset_id': 2,
      'scope_id': 5,
      'provider': 'claude-code',
      'model': null,
      'effort': null,
      'permission_mode': 'ask',
      'state': 'stopped',
      'my_role': 'type',
      ...more,
    };

/// A stand-in controller for the launch form.
class _Factory implements FactoryTransport {
  var sessions = <Map<String, Object?>>[];
  var modes = ['unattended', 'ask', 'full_access'];
  // Null: no answer comes.
  (int, String)? answer = (201, '{"state":"running"}');
  Completer<void>? hold; // A POST waits for it.
  bool listFails = false;
  int choicesStatus = 200;
  bool olderChoices = false; // As a 4.6 controller answers.
  bool noRepository = false;
  String? hostWarning; // Null: as a factory without the field answers.
  String observed = 'absent'; // The status of the team's Supervisor.
  String? source; // Who set it: 'team' or 'factory'.
  var directed = [2];
  final posts = <Map<String, Object?>>[];
  int signIns = 0;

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
      await hold?.future;
      sessions = [...created, ...sessions];
      final (status, body) = answer ?? (throw TimeoutException('post'));
      return FactoryResponse(status, utf8.encode(body));
    }
    final path = uri.path.replaceFirst('/api/v1/', '');
    // Each team has its own repositories and Supervisor.
    final team = int.parse(
      RegExp(r'presets/(\d+)').firstMatch(path)?[1] ?? '2',
    );
    return switch (path.replaceFirst('presets/$team', 'presets/2')) {
      'auth/me' => reply({'directed_preset_ids': directed}),
      'agent-teams/presets' => reply({
        'presets': [
          for (final (id, name) in [(1, 'Watchers'), (2, 'Builders')])
            {
              'id': id,
              'name': name,
              'description': null,
              'autonomy_enabled': true,
              'dispatch_paused': false,
            },
        ],
      }),
      'agent-teams/presets/2/github-scopes' => reply({
        'scopes': [
          if (!noRepository)
            {
              'id': 5,
              'preset_id': team,
              'repo_owner': 'octo',
              'repo_name': 'app',
            },
          if (!noRepository)
            {
              'id': 6,
              'preset_id': team,
              'repo_owner': 'octo',
              'repo_name': 'web',
            },
        ],
      }),
      'agent-teams/presets/2/summary' => reply({
        'preset_id': team,
        'supervisor_source': source,
        'supervisor_observation': {
          'status': observed,
          'actor_id': observed == 'none' ? null : (team == 2 ? 4 : 5),
          'address': null,
          'checked_at': null,
          'next_check_at': null,
          'note': null,
          'attention': null,
        },
        'campaign': null,
      }),
      'supervisor-sessions/launch-options' => reply({
        if (hostWarning != null) 'host_warning': hostWarning,
        'default_model': 'opus',
        'default_effort': 'high',
        'team_models': [
          {'model': 'sonnet', 'slot_names': [], 'selectable': true},
        ],
        if (!olderChoices) 'permission_modes': modes,
        if (!olderChoices) 'efforts': ['low', 'high'],
      }, choicesStatus),
      'supervisor-sessions' => reply(sessions, listFails ? 500 : 200),
      _ => reply({}, 404),
    };
  }

  @override
  void close() {}
}

final _origin = Uri.parse('http://127.0.0.1:8000');
final _launch = find.widgetWithText(FilledButton, 'Launch');
const _unconfirmed = 'The factory has not confirmed the launch.';
const _other =
    'This team has another Supervisor. Choose a team that has none of its own.';

/// Shows the form. [refused] is the code of a refused restart of the first
/// session.
Future<void> _show(
  WidgetTester tester,
  _Factory factory, {
  String? refused,
  bool? allowed = true,
  Brightness mode = Brightness.light,
}) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = const Size(390, 844);
  addTearDown(tester.view.reset);
  final client = FactoryClient(
    transport: factory,
    credentialSource: (at) => PhoneSession(at, 'fake-phone-session'),
  );
  addTearDown(client.close);
  final from = refused == null
      ? null
      : (await client.supervisorSessions(_origin)).first;
  await tester.pumpWidget(const SizedBox()); // A new form each time.
  await tester.pumpWidget(
    PhoneControl(
      allowed: allowed,
      signInAgain: () => factory.signIns++,
      child: MaterialApp(
        debugShowCheckedModeBanner: false,
        theme: blueHourTheme(mode),
        home: SupervisorLaunchForm(
          client: client,
          origin: _origin,
          teamId: 2,
          from: from,
          refusal: refused,
          onSignInRequired: () => fail('Unexpected sign-in request.'),
        ),
      ),
    ),
  );
  await tester.pumpAndSettle();
}

/// Shows [child] as a part of a team page.
Future<FactoryClient> _page(
  WidgetTester tester,
  _Factory factory,
  Widget Function(FactoryClient, SupervisorSession?) child, {
  bool? allowed = true,
}) async {
  final client = FactoryClient(
    transport: factory,
    credentialSource: (at) => PhoneSession(at, 'fake-phone-session'),
  );
  addTearDown(client.close);
  final session = (await client.supervisorSessions(_origin)).firstOrNull;
  await tester.pumpWidget(const SizedBox());
  await tester.pumpWidget(
    PhoneControl(
      allowed: allowed,
      signInAgain: () {},
      child: MaterialApp(home: Scaffold(body: child(client, session))),
    ),
  );
  await tester.pumpAndSettle();
  return client;
}

Future<void> _tap(WidgetTester tester, Finder target) async {
  await tester.ensureVisible(target);
  await tester.pumpAndSettle();
  await tester.tap(target);
  await tester.pumpAndSettle();
}

Future<void> _choose(WidgetTester tester, String field, String value) async {
  await _tap(tester, find.byKey(ValueKey('launch-$field')));
  await _tap(tester, find.text(value).last);
}

bool _enabled(WidgetTester tester) =>
    tester.widget<FilledButton>(_launch).onPressed != null;

void main() {
  setUpAll(loadSdkFonts);

  testWidgets('lists only directed teams', (tester) async {
    await _show(tester, _Factory());
    await _tap(tester, find.byKey(const ValueKey('launch-Team')));
    expect(find.text('Builders'), findsWidgets);
    expect(find.text('Watchers'), findsNothing);
  });

  testWidgets('says what a launch does to the Supervisor', (tester) async {
    const mine = 'This team already uses your Supervisor.';
    const after = 'After the launch, this team uses your Supervisor.';
    const unknown =
        "A launch may change this team's Supervisor. The factory does not "
        'replace one that is set directly for the team.';
    // role: of a visible session of the team's own Supervisor.
    for (final (source, role, status, text) in [
      ('team', 'type', 'absent', mine),
      ('factory', 'type', 'absent', mine),
      ('team', 'watch', 'absent', _other),
      ('factory', 'watch', 'absent', after),
      (null, null, 'none', after),
      (null, 'watch', 'absent', unknown),
      ('team', null, 'absent', unknown),
      ('elsewhere', 'watch', 'absent', unknown),
    ]) {
      final factory = _Factory()
        ..source = source
        ..observed = status
        ..sessions = [
          _session(9, more: {'actor_id': 9}), // Own, of another actor.
          if (role != null) _session(8, more: {'my_role': role}),
        ];
      await _show(tester, factory);
      final reason = '$source $role $status';
      expect(find.text(text), findsOneWidget, reason: reason);
      expect(_enabled(tester), text != _other, reason: reason);
    }
  });

  testWidgets('another Supervisor keeps Launch off for its team only', (
    tester,
  ) async {
    for (final refused in [false, true]) {
      final factory = _Factory()..directed = [1, 2];
      if (refused) {
        factory.answer = (409, '{"detail":"team_has_other_supervisor"}');
      } else {
        factory
          ..source = 'team'
          ..sessions = [
            _session(8, more: {'my_role': 'watch'}),
          ];
      }
      await _show(tester, factory);
      if (refused) await _tap(tester, _launch);
      final reason = find.text(
        refused ? '$_other Nothing was changed.' : _other,
      );
      expect(reason, findsOneWidget);
      await _choose(tester, 'Harness', 'Codex CLI');
      expect(reason, findsOneWidget);
      expect(_enabled(tester), false);
      await _choose(tester, 'Team', 'Watchers');
      expect(reason, findsNothing);
      expect(_enabled(tester), true);
    }
  });

  testWidgets('Launch is off while the own Supervisor of the team runs', (
    tester,
  ) async {
    const stop = 'Stop the current Supervisor first.';
    final factory = _Factory()
      ..directed = [1, 2]
      ..sessions = [
        _session(8, more: {'state': 'running'}),
      ];
    await _show(tester, factory);
    expect(find.text(stop), findsOneWidget);
    expect(_enabled(tester), false);
    await _choose(tester, 'Team', 'Watchers');
    expect(find.text(stop), findsNothing);
    expect(_enabled(tester), true);
    factory.sessions = [
      _session(8, more: {'state': 'running', 'my_role': 'watch'}),
    ];
    await _show(tester, factory);
    expect(_enabled(tester), true);
  });

  testWidgets('chooses no team that the person does not direct', (
    tester,
  ) async {
    await _show(tester, _Factory()..directed = [1]); // Opened from team 2.
    expect(
      find.text(
        'You are not a Director of that team. Choose a team that you direct.',
      ),
      findsOneWidget,
    );
    expect(_launch, findsNothing);
    await _choose(tester, 'Team', 'Watchers');
    expect(_enabled(tester), true);
  });

  testWidgets('offers Launch from a team when no own Supervisor runs', (
    tester,
  ) async {
    final offer = find.text('Launch Supervisor');
    var reads = 0;
    Widget button(FactoryClient client, SupervisorSession? session) =>
        SupervisorLaunchButton(
          client: client,
          origin: _origin,
          teamId: 2,
          session: session,
          onChanged: () => reads++,
          onSignInRequired: () {},
        );
    for (final (allowed, state, role, shown) in [
      (false, null, 'type', false),
      (null, null, 'type', false),
      (true, 'running', 'type', false),
      (true, 'stopping', 'type', false),
      (true, 'running', 'watch', true),
      (true, 'stopped', 'type', true),
      (true, null, 'type', true),
    ]) {
      final factory = _Factory()
        ..sessions = [
          if (state != null)
            _session(8, more: {'state': state, 'my_role': role}),
        ];
      await _page(tester, factory, button, allowed: allowed);
      expect(
        offer,
        shown ? findsOneWidget : findsNothing,
        reason: '$allowed $state $role',
      );
    }
    await _tap(tester, offer);
    expect(find.byType(SupervisorLaunchForm), findsOneWidget);
    expect(find.text('Builders'), findsOneWidget);
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(reads, 1);
  });

  testWidgets('a launch after a refused restart drops the old reason', (
    tester,
  ) async {
    final reason = find.text(
      launchSolves['supervisor_permission_mode_not_allowed']!,
    );
    for (final launched in [true, false]) {
      final factory = _Factory()
        ..answer = (409, '{"detail":"supervisor_permission_mode_not_allowed"}')
        ..sessions = [
          _session(
            8,
            more: {'permission_mode': 'full_access', 'can_restart': true},
          ),
        ];
      SupervisorSession? current;
      // A team page: each change reads the session again.
      await _page(
        tester,
        factory,
        (client, first) => StatefulBuilder(
          builder: (context, rebuild) => SupervisorActions(
            session: current ?? first!,
            client: client,
            origin: _origin,
            onChanged: () async {
              final next = (await client.supervisorSessions(_origin)).first;
              rebuild(() => current = next);
            },
            onSignInRequired: () {},
          ),
        ),
      );
      await _tap(tester, find.text('Start again'));
      await _tap(tester, find.text('Start fresh'));
      if (launched) {
        factory
          ..answer = (201, '{"state":"running"}')
          ..created = [
            _session(9, more: {'state': 'running'}),
          ];
        await _tap(tester, find.text('Ask in the terminal'));
        await _tap(tester, _launch);
        expect(find.text('Your Supervisor is running.'), findsOneWidget);
      }
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(reason, launched ? findsNothing : findsOneWidget);
    }
  });

  testWidgets('opens filled in after a refused restart', (tester) async {
    for (final (code, opens) in [
      ('supervisor_model_incompatible', true),
      ('supervisor_restart_unbound', true),
      ('supervisor_permission_mode_not_allowed', true),
      ('supervisor_end_unproven', false),
    ]) {
      final factory = _Factory()
        ..answer = (409, '{"detail":"$code"}')
        ..sessions = [
          _session(8, more: {'state': 'running', 'can_restart': true}),
        ];
      var reads = 0;
      await _page(
        tester,
        factory,
        (client, session) => SupervisorActions(
          session: session!,
          client: client,
          origin: _origin,
          onChanged: () => reads++,
          onSignInRequired: () {},
        ),
      );
      await _tap(tester, find.text('Restart Supervisor'));
      await _tap(tester, find.text('Start fresh'));
      expect(
        find.byType(SupervisorLaunchForm),
        opens ? findsOneWidget : findsNothing,
        reason: code,
      );
      if (opens) {
        expect(
          find.text('The restart was refused. ${launchSolves[code]}'),
          findsOneWidget,
        );
        expect(find.text('Stop the current Supervisor first.'), findsOneWidget);
        expect(reads, 0, reason: code);
        await tester.pageBack();
        await tester.pumpAndSettle();
        // The team page says the same reason.
        expect(find.text(launchSolves[code]!), findsOneWidget);
      }
      expect(reads, 1, reason: code);
    }
  });

  testWidgets('says that a team has no repository', (tester) async {
    await _show(tester, _Factory()..noRepository = true);
    expect(find.text('This team has no repository.'), findsOneWidget);
    expect(_enabled(tester), false);
  });

  testWidgets('takes the defaults from the last own session', (tester) async {
    final factory = _Factory()
      ..sessions = [
        _session(9, more: {'my_role': 'watch', 'effort': 'high'}),
        _session(8, more: {'scope_id': 6, 'model': 'sonnet', 'effort': 'low'}),
      ];
    await _show(tester, factory);
    await _tap(tester, _launch);
    expect(factory.posts.single, {
      'preset_id': 2,
      'scope_id': 6,
      'provider': 'claude-code',
      'model': 'sonnet',
      'effort': 'low',
      'permission_mode': 'ask',
    });
    expect(find.text('Your Supervisor is running.'), findsOneWidget);
    // A launched Supervisor keeps Launch off, also for another harness.
    await _choose(tester, 'Harness', 'Codex CLI');
    expect(_enabled(tester), false);
  });

  testWidgets('never offers full access', (tester) async {
    final factory = _Factory()
      ..sessions = [
        _session(8, more: {'permission_mode': 'full_access'}),
      ];
    await _show(tester, factory);
    expect(find.text('Full access'), findsNothing);
    expect(
      find.text('Full access is not offered on the phone. Use the web app.'),
      findsOneWidget,
    );
    // The last mode is not offered, so the owner chooses again.
    expect(_enabled(tester), false);
    await _tap(tester, find.text('Ask in the terminal'));
    await _tap(tester, _launch);
    expect(factory.posts.single['permission_mode'], 'ask');
  });

  testWidgets('a chosen mode stays when the harness changes', (tester) async {
    final factory = _Factory();
    await _show(tester, factory);
    final answers = find.textContaining(
      'Chat messages wait too. Each chat answer needs a permission there. '
      'What your own settings already allow',
    );
    await _tap(tester, find.text('Ask in the terminal'));
    expect(answers, findsOneWidget); // Claude Code
    await _choose(tester, 'Harness', 'Codex CLI');
    expect(answers, findsOneWidget);
    await _tap(tester, _launch);
    expect(factory.posts.single['provider'], 'codex-cli');
    expect(factory.posts.single['permission_mode'], 'ask');
  });

  testWidgets('sends one launch for two taps', (tester) async {
    final factory = _Factory()..hold = Completer<void>();
    await _show(tester, factory);
    await tester.ensureVisible(_launch);
    await tester.pumpAndSettle();
    await tester.tap(_launch);
    await tester.tap(_launch);
    await tester.pump();
    // The choices are fixed while the launch is on its way.
    final ask = find.text('Ask in the terminal');
    await tester.ensureVisible(ask);
    await tester.tap(ask);
    await tester.pump();
    final modes = tester.widget<RadioGroup<String>>(
      find.byType(RadioGroup<String>),
    );
    expect(modes.groupValue, 'unattended');
    factory.hold!.complete();
    await tester.pumpAndSettle();
    expect(factory.posts.length, 1);
  });

  testWidgets('a failed first read says that nothing was sent', (tester) async {
    final factory = _Factory();
    await _show(tester, factory);
    factory.listFails = true;
    await _tap(tester, _launch);
    expect(factory.posts, isEmpty);
    expect(
      find.text('The session list could not be read. Nothing was sent.'),
      findsOneWidget,
    );
  });

  testWidgets('a match is shown once, then Launch sends again', (tester) async {
    final factory = _Factory()..answer = null;
    await _show(tester, factory);
    await _tap(tester, _launch);
    expect(find.text(_unconfirmed), findsOneWidget);
    await _tap(tester, find.text('Check again'));
    expect(find.text(_unconfirmed), findsOneWidget);
    expect(factory.posts.length, 1);
    factory.sessions = [
      _session(11, more: {'state': 'failed'}),
    ];
    await _tap(tester, _launch);
    expect(find.text('The Supervisor did not start.'), findsOneWidget);
    expect(find.text('Check again'), findsNothing);
    expect(factory.posts.length, 1);
    await _tap(tester, _launch);
    expect(factory.posts.length, 2);
  });

  testWidgets('several matches say so and choose none', (tester) async {
    final factory = _Factory()
      ..answer = (500, '')
      ..created = [_session(11), _session(10)];
    await _show(tester, factory);
    for (var press = 0; press < 2; press++) {
      await _tap(tester, _launch);
      expect(find.textContaining('more than one new session'), findsOneWidget);
    }
    expect(factory.posts.length, 1);
  });

  testWidgets('asks before replacing an external Supervisor', (tester) async {
    final factory = _Factory()
      ..answer = (409, '{"detail":"external_supervisor_recent"}');
    await _show(tester, factory);
    await _tap(tester, _launch);
    expect(find.text('Another Supervisor checked in recently'), findsOneWidget);
    await _tap(tester, find.text('Cancel'));
    expect(factory.posts.single.containsKey('confirm_external_stopped'), false);
    await _tap(tester, _launch);
    factory.answer = (201, '{"state":"running"}');
    await _tap(tester, find.text('I stopped it'));
    expect(factory.posts.length, 3);
    expect(factory.posts.last['confirm_external_stopped'], true);
  });

  testWidgets('shows fixed text and offers a new sign-in', (tester) async {
    final factory = _Factory();
    await _show(tester, factory);
    for (final (status, body, text) in [
      (
        409,
        '{"detail":"supervisor_launch_failed","failure_code":"supervisor_trust_busy"}',
        'Claude Code agents are running',
      ),
      // As the web page: a known step says more than an unknown code.
      (
        409,
        '{"detail":"new_code","failure_code":"supervisor_checkout_failed"}',
        'The copy of the repository could not be prepared.',
      ),
      (403, '{"detail":"not_team_director"}', 'Only a Director'),
    ]) {
      factory.answer = (status, body);
      await _tap(tester, _launch);
      expect(find.textContaining(text), findsOneWidget);
    }
    expect(find.text('Sign in again to control it'), findsNothing);
    factory.answer = (403, '{"detail":"supervisor_control_required"}');
    await _tap(tester, _launch);
    await _tap(tester, find.text('Sign in again to control it'));
    expect(factory.signIns, 1);
  });

  testWidgets('a refused value is not chosen again', (tester) async {
    for (final (code, reason, chosen) in [
      ('supervisor_restart_unbound', 'no longer tied', true),
      ('supervisor_model_incompatible', 'Choose a model.', false),
      ('supervisor_permission_mode_not_allowed', 'Choose a mode.', false),
    ]) {
      final factory = _Factory()
        ..sessions = [
          _session(8, more: {'scope_id': 6, 'model': 'sonnet'}),
        ];
      await _show(tester, factory, refused: code);
      expect(find.textContaining('The restart was refused.'), findsOneWidget);
      expect(find.textContaining(reason), findsOneWidget);
      expect(find.text('octo/web'), findsOneWidget);
      expect(_enabled(tester), chosen, reason: code);
      // Another harness does not choose it either.
      await _choose(tester, 'Harness', 'Codex CLI');
      await _choose(tester, 'Harness', 'Claude Code');
      expect(_enabled(tester), chosen, reason: code);
    }
  });

  testWidgets('an active old session keeps Launch off', (tester) async {
    final factory = _Factory()
      ..sessions = [
        _session(8, more: {'state': 'running'}),
      ];
    await _show(tester, factory, refused: 'supervisor_restart_unbound');
    expect(find.text('Stop the current Supervisor first.'), findsOneWidget);
    expect(_enabled(tester), false);
  });

  testWidgets('says why an older factory has no choices', (tester) async {
    const needs = 'A launch from a phone needs a factory with version 4.7';
    const unread = 'The factory could not be read.';
    final older = _Factory()..olderChoices = true;
    await _show(tester, older, allowed: null);
    expect(find.textContaining(needs), findsOneWidget);
    expect(_enabled(tester), false);
    // Another failure keeps the read error.
    final failing = _Factory()..choicesStatus = 500;
    await _show(tester, failing);
    expect(find.textContaining(unread), findsOneWidget);
    expect(find.textContaining(needs), findsNothing);
  });

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('launch golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        await _show(tester, _Factory(), mode: mode);
        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/launch_${mode.name}$suffix.png'),
        );
      });
    }
  }

  for (final (name, sent, shown) in [
    ('a warning', _words, _words),
    ('a factory without the field', null, null),
    ('a blank warning', '  ', null),
    ('control characters', 'Low\u001b disk\n\u202espace', 'Low disk space'),
    ('a very long warning', 'x' * 400, 'x' * 300),
  ]) {
    testWidgets('$name before Launch, and Launch still works', (tester) async {
      final factory = _Factory()..hostWarning = sent;
      await _show(tester, factory);
      expect(
        find.byIcon(Icons.warning_amber_outlined),
        shown == null ? findsNothing : findsOneWidget,
      );
      if (shown != null) expect(find.text(shown), findsOneWidget);

      await tester.ensureVisible(_launch);
      await tester.tap(_launch);
      await tester.pumpAndSettle();
      expect(factory.posts, hasLength(1));
    });
  }

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets('launch warning golden, ${scale}x text in ${mode.name}', (
        tester,
      ) async {
        tester.platformDispatcher.textScaleFactorTestValue = scale;
        addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
        await _show(tester, _Factory()..hostWarning = _words, mode: mode);
        await tester.ensureVisible(_launch);
        await tester.pumpAndSettle();
        final suffix = scale == 1.0 ? '' : '_200pct';
        await expectLater(
          find.byType(MaterialApp),
          matchesGoldenFile('goldens/launch_warning_${mode.name}$suffix.png'),
        );
      });
    }
  }
}

const _words =
    'The host is low on memory. New work waits until this ends. You can '
    'start anyway.';
