import 'dart:async';
import 'dart:collection';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/read_components.dart';
import 'package:synth_mobile/relative_time.dart' show compactLocalTime;
import 'package:synth_mobile/supervisor_card.dart' show PhoneControl;
import 'package:synth_mobile/supervisor_launch.dart' show SupervisorLaunchButton;
import 'package:synth_mobile/terminal_screen.dart';
import 'package:synth_mobile/teams_screen.dart';

import 'factory_fixture.dart' show fixture;
import 'overflow_actions.dart';
import 'overview_campaign_fixture.dart';

const _path = '/api/v1/agent-teams/presets';
const _teamName = '[Crew](https://example.test/crew)';
const _actor = '<b>Sam</b> https://example.test/sam';
const _report = '**Queue clear**\n[issue](https://example.test/1)';
const _checked = '2001-02-03T08:12:34.123456+05:30';
const _next = '2001-02-03T09:00:00+05:30';

final class _Wire implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse>>();
  final visits = <Uri>[];
  final consoleVisits = <String>[];
  // Supervisor session reads have their own replies. The default is no session.
  final consoles = Queue<FactoryResponse>();

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path.startsWith('/api/v1/supervisor-sessions')) {
      consoleVisits.add('${uri.path}?${uri.query}');
      return consoles.isEmpty
          ? FactoryResponse(200, utf8.encode('[]'))
          : consoles.removeFirst();
    }
    visits.add(uri);
    return replies.removeFirst();
  }

  @override
  void close() {}
}

FactoryResponse _ok(Map<String, Object?> data) =>
    FactoryResponse(200, utf8.encode(jsonEncode(data)));

final _roster = _ok({
  'presets': [
    {
      'id': 1,
      'name': _teamName,
      'description': 'Release engineering',
      'autonomy_enabled': true,
      'dispatch_paused': false,
      'slots': [
        {'enabled': false},
      ],
    },
    {'id': 2, 'name': 'Quiet team'},
  ],
});

Map<String, Object?> _observation({
  String status = 'healthy',
  String? checked = _checked,
  String? next = _next,
  String? attention,
  String? note = _report,
}) => {
  'status': status,
  'actor_id': 3,
  'address': {'actor_id': 3, 'display_name': _actor},
  'checked_at': checked,
  'next_check_at': next,
  'grace_seconds': 60,
  'attention': attention,
  'note': note,
};

FactoryResponse _summary(int id, [Map<String, Object?>? observation]) => _ok({
  'preset_id': id,
  if (observation != null) 'supervisor_observation': observation,
});

FactoryResponse _attentionSummary(
  DateTime checked,
  DateTime until, {
  bool hold = false,
  bool review = false,
  bool complete = true,
}) => _ok({
  'preset_id': 1,
  'checked_at': checked.toUtc().toIso8601String(),
  'valid_until': until.toUtc().toIso8601String(),
  'coverage_complete': complete,
  'coverage_reason': [if (!complete) {'code': 'observation_timeout'}],
  'next_actor_coverage_complete': complete,
  'next_actors': [if (hold || review) 'operator'],
  'hold_code': hold ? 'hold' : null,
  'attention': [if (hold) {'code': 'hold'}],
  'human_actions': [
    if (review)
      {
        'scope_id': 51,
        'issue_number': 123,
        'work_item_id': 789,
        'kind': 'review_pr',
        'state': 'requested',
        'source': 'dispatch',
        'assessment_current': true,
      },
  ],
  'waiting_input': [],
  'required_ci_unreadable': [],
  'supervisor_observation': _observation(),
});

Finder _key(String key) => find.byKey(ValueKey(key));

Future<void> _open(
  WidgetTester t,
  _Wire wire, {
  bool pickTeam = false,
  int? selectedTeamId,
  ValueChanged<TeamSelection?>? onPicked,
  VoidCallback? onAuth,
  double textScale = 1,
  ThemeData? theme,
  bool control = false,
}) async {
  final client = FactoryClient(transport: wire, now: t.binding.clock.now);
  Widget phone(Widget app) => control
      ? PhoneControl(allowed: true, signInAgain: () {}, child: app)
      : app;
  await t.pumpWidget(
    phone(MaterialApp(
      theme: theme,
      builder: (context, child) => MediaQuery(
        data: MediaQuery.of(
          context,
        ).copyWith(textScaler: TextScaler.linear(textScale)),
        child: child!,
      ),
      home: Scaffold(
        body: Builder(
          builder: (context) => TextButton(
            onPressed: () async {
              final result = await Navigator.of(context).push<TeamSelection>(
                MaterialPageRoute(
                  builder: (_) => TeamsScreen(
                    client: client,
                    origin: Uri.parse('https://factory.test'),
                    onSignInRequired: onAuth ?? () => fail('Unexpected 401'),
                    pickTeam: pickTeam,
                    selectedTeamId: selectedTeamId,
                  ),
                ),
              );
              onPicked?.call(result);
            },
            child: const Text('Open roster'),
          ),
        ),
      ),
    )),
  );
  await t.tap(find.text('Open roster'));
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
  await t.pump();
}

Future<void> _detail(WidgetTester t, int id) async {
  await t.ensureVisible(_key('team-$id'));
  await t.tap(_key('team-$id'));
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
  await t.pump();
}

Future<void> _pull(WidgetTester t, String key) async {
  await t.drag(_key(key), const Offset(0, 360));
  await t.pumpAndSettle();
}

String _expectedLocal(BuildContext context, String instant) {
  final local = DateTime.parse(instant).toLocal();
  String two(int v) => v.toString().padLeft(2, '0');
  final offset = local.timeZoneOffset;
  return '${compactLocalTime(context, local)} '
      'UTC${offset.isNegative ? '-' : '+'}${two(offset.inHours.abs())}:'
      '${two(offset.inMinutes.abs() % 60)}';
}

void main() {
  const review = 'PR review requested · #123';
  const hold = 'Team on hold';
  const clear = 'No Director action reported.';
  const stale = 'Reasons unknown · observation is stale.';
  const incomplete = 'Reasons unknown · observation is incomplete.';

  testWidgets('team evidence opens locally; only an item reason reads the exact item', (t) async {
    final now = t.binding.clock.now();
    final until = now.add(const Duration(seconds: 25));
    final detail = fixture('work-item', 'pending');
    final item = detail['work_item']['item'];
    item['id'] = 789;
    item['issue_number'] = 123;
    item['issue_title'] = 'Requested review';
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        _attentionSummary(now, until, hold: true, review: true),
        _ok(detail),
        const FactoryResponse(401, []),
      ]);
    var auth = 0;
    await _open(t, wire, onAuth: () => auth++);
    await _detail(t, 1);
    final labels = t.semantics.simulatedAccessibilityTraversal()
        .map((node) => node.getSemanticsData().label).join('\n');
    for (final reason in [review, hold]) {
      expect(labels, matches(RegExp(
        'Read just now.*Team #1.*Why it needs you.*${RegExp.escape(reason)}.*Team members',
        dotAll: true,
      )));
      final target = t.getSemantics(find.text(reason));
      expect(target.rect.height, greaterThanOrEqualTo(48));
      expect(target.rect.width, greaterThanOrEqualTo(48));
    }

    await t.tap(find.text(hold));
    await t.pumpAndSettle();
    expect(find.text('$_teamName · Team #1'), findsOneWidget);
    expect(find.textContaining('$hold\nSummary valid until '), findsOneWidget);
    final dismiss = find.widgetWithText(OutlinedButton, 'Hide detail');
    expect(t.getSize(dismiss).height, greaterThanOrEqualTo(48));
    await t.ensureVisible(dismiss);
    await t.tap(dismiss);
    await t.pumpAndSettle();
    expect(find.text('$_teamName · Team #1'), findsNothing);
    expect(wire.visits.map((u) => u.path), [_path, '$_path/1/summary']);

    await Scrollable.ensureVisible(t.element(find.text(review)), alignment: .5);
    await t.pumpAndSettle();
    await t.tap(find.text(review).hitTestable());
    await t.pumpAndSettle();
    expect(find.widgetWithText(AppBar, 'Work item'), findsOneWidget);
    expect(find.text('Requested review'), findsOneWidget);
    await refreshVisible(t);
    expect(auth, 1);
    expect(find.text('Requested review'), findsNothing);
    expect(find.text(hold), findsNothing);
    expect(wire.visits.map((u) => u.toString()), [
      'https://factory.test$_path',
      'https://factory.test$_path/1/summary',
      'https://factory.test/api/v1/factory/work-items/789',
      'https://factory.test/api/v1/factory/work-items/789',
    ]);
  });

  testWidgets('both positive and quiet team evidence expire at valid_until without a read', (t) async {
    final now = t.binding.clock.now();
    final first = now.add(const Duration(seconds: 5));
    final second = now.add(const Duration(seconds: 10));
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        _attentionSummary(now, first, hold: true),
        _attentionSummary(now, second),
      ]);
    await _open(t, wire);
    await _detail(t, 1);
    await t.tap(find.text(hold));
    await t.pumpAndSettle();
    expect(find.text('Hide detail'), findsOneWidget);
    await t.pump(first.difference(t.binding.clock.now()));
    expect(find.text(stale), findsOneWidget);
    expect(find.text(hold), findsNothing);
    expect(find.text('Hide detail'), findsNothing);
    expect(find.text(clear), findsNothing);
    await refreshVisible(t);
    await t.pump(second.difference(t.binding.clock.now()) - const Duration(milliseconds: 1));
    expect(find.text(clear), findsOneWidget);
    await t.pump(const Duration(milliseconds: 1));
    expect(find.text(stale), findsOneWidget);
    expect(find.text(clear), findsNothing);
    expect(wire.visits.map((u) => u.path), [_path, '$_path/1/summary', '$_path/1/summary']);
  });

  testWidgets('missing, partial, failed, and rate-limited team reads never claim clear', (t) async {
    final now = t.binding.clock.now();
    final until = now.add(const Duration(minutes: 2));
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        const FactoryResponse(503, []),
        _attentionSummary(now, until, review: true, complete: false),
        const FactoryResponse(503, []),
        const FactoryResponse(429, [], retryAfter: '60'),
      ]);
    await _open(t, wire);
    await _detail(t, 1);
    expect(find.text('Team summary unavailable'), findsOneWidget);
    expect(find.text(incomplete), findsOneWidget);
    expect(find.text(clear), findsNothing);
    await refreshVisible(t);
    expect(find.text('Other reasons unknown · observation is incomplete.'), findsOneWidget);
    expect(find.text(review), findsOneWidget);
    for (var attempt = 0; attempt < 2; attempt++) {
      await refreshVisible(t);
      expect(find.text(stale), findsOneWidget);
      expect(find.text(review), findsNothing);
      expect(find.text(clear), findsNothing);
      expect(find.text('Check-in: Healthy'), findsOneWidget);
    }
    await expectRefreshDisabled(t);
    expect(wire.visits.map((u) => u.path), [_path, ...List.filled(4, '$_path/1/summary')]);
  });

  testWidgets('a summary 401 clears both the reason preview and expanded team evidence', (t) async {
    final now = t.binding.clock.now();
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        _attentionSummary(now, now.add(const Duration(minutes: 1)), hold: true),
        const FactoryResponse(401, []),
      ]);
    var auth = 0;
    await _open(t, wire, onAuth: () => auth++);
    await _detail(t, 1);
    await t.tap(find.text(hold));
    await t.pumpAndSettle();
    expect(find.text('$_teamName · Team #1'), findsOneWidget);
    await refreshVisible(t);
    expect(auth, 1);
    expect(find.text('Why it needs you'), findsNothing);
    expect(find.text(hold), findsNothing);
    expect(find.text('$_teamName · Team #1'), findsNothing);
    expect(find.text(_report), findsNothing);
    await t.pump(const Duration(minutes: 1));
    expect(wire.visits.map((u) => u.path), [_path, '$_path/1/summary', '$_path/1/summary']);
  });

  testWidgets('a refused team summary still allows an independent members read', (t) async {
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        _summary(1, _observation()),
        const FactoryResponse(403, []),
        _ok({
          'id': 1,
          'slots': [
            {'display_name': 'Private member', 'id': 95, 'preset_id': 1},
          ],
        }),
        const FactoryResponse(403, []),
      ]);
    await _open(t, wire);
    await _detail(t, 1);
    expect(find.text('Check-in: Healthy'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text('Check-in: Healthy'), findsNothing);
    expect(find.text('Why it needs you'), findsNothing);
    expect(find.text('Read just now'), findsNothing);
    expect(find.text('Retry'), findsNothing);
    await t.tap(_key('open-team-members'));
    await t.pumpAndSettle();
    expect(find.text('Private member'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text('Private member'), findsNothing);
    expect(_key('watch-member-terminal-95'), findsNothing);
    await t.pump(const Duration(minutes: 1));
    await t.pumpAndSettle();
    await t.pageBack();
    await t.pumpAndSettle();
    expect(find.text('Not allowed'), findsOneWidget);
    expect(wire.visits.map((u) => u.path), [
      _path, '$_path/1/summary', '$_path/1/summary', '$_path/1', '$_path/1',
    ]);
  });

  testWidgets('a refused roster clears the picker but still permits All teams', (t) async {
    final wire = _Wire()
      ..replies.addAll([_roster, const FactoryResponse(403, [])]);
    TeamSelection? selection;
    await _open(t, wire, pickTeam: true, selectedTeamId: 1, onPicked: (value) => selection = value);
    expect(find.text(_teamName), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text(_teamName), findsNothing);
    expect(find.text('Team roster unavailable'), findsNothing);
    await expectRefreshDisabled(t);
    await t.pump(const Duration(minutes: 1));
    await t.pumpAndSettle();
    expect(wire.visits, hasLength(2));
    await t.tap(_key('team-all'));
    await t.pumpAndSettle();
    expect(selection, isNotNull);
    expect(selection!.team, isNull);
  });

  testWidgets('a backoff from Members hides even an unexpired team all-clear', (t) async {
    final now = t.binding.clock.now();
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        _attentionSummary(now, now.add(const Duration(minutes: 2))),
        const FactoryResponse(429, [], retryAfter: '60'),
      ]);
    await _open(t, wire);
    await _detail(t, 1);
    expect(find.text(clear), findsOneWidget);
    await t.tap(_key('open-team-members'));
    await t.pumpAndSettle();
    expect(find.text('Reads paused'), findsOneWidget);
    await t.pageBack();
    await t.pumpAndSettle();
    expect(find.text(clear), findsNothing);
    expect(find.text(stale), findsOneWidget);
    expect(find.text('Check-in: Healthy'), findsOneWidget);
    expect(wire.visits.map((u) => u.path), [_path, '$_path/1/summary', '$_path/1']);
  });

  testWidgets('a team page offers to launch a Supervisor for its team', (t) async {
    final wire = _Wire()..replies.addAll([_roster, _summary(2, _observation())]);
    await _open(t, wire, control: true);
    await _detail(t, 2);
    expect(t.widget<SupervisorLaunchButton>(find.byType(SupervisorLaunchButton)).teamId, 2);
    expect(find.text('Launch Supervisor'), findsOneWidget);
  });

  testWidgets('one selected summary drives the campaign headline and Supervisor', (t) async {
    FactoryResponse summary(Map<String, Object?> campaign) => _ok({
      'preset_id': 1,
      'supervisor_observation': _observation(),
      'campaign': campaign,
    });
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        summary(teamCampaign()),
        const FactoryResponse(503, []),
        summary(teamCampaign(status: 'finishing', done: 0, scope: null, closed: 0)),
        summary(teamCampaign(status: 'finished')),
        _summary(1, _observation()),
      ]);
    await _open(t, wire);
    await _detail(t, 1);
    expect(find.text('12 of 18 done'), findsOneWidget);
    expect(find.text('6 closed without delivery'), findsOneWidget);
    expect(find.text('scope unknown'), findsNothing);
    expect(find.text('Check-in: Healthy'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Stale · refresh failed'), findsOneWidget);
    expect(find.text('12 of 18 done'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('0 done'), findsOneWidget);
    expect(find.text('scope unknown'), findsOneWidget);
    expect(find.textContaining('closed without delivery'), findsNothing);
    for (var i = 0; i < 2; i++) {
      await refreshVisible(t);
      expect(find.text('Active campaign'), findsNothing);
      expect(find.text('scope unknown'), findsNothing);
      expect(find.text('Check-in: Healthy'), findsOneWidget);
    }
    expect(wire.visits.skip(1).map((u) => u.toString()).toSet(), {
      'https://factory.test$_path/1/summary',
    });
  });

  for (final brightness in Brightness.values) {
    testWidgets('Supervisor health stays explicit in $brightness', (t) async {
      final wire = _Wire()
        ..replies.addAll([
          _roster,
          _summary(1, _observation()),
          _summary(1, _observation(status: 'late')),
          _summary(
            1,
            _observation(
              status: 'absent',
              attention: 'Supervisor check-in overdue',
            ),
          ),
          _summary(1, _observation(status: 'unrecognised')),
          _summary(1, {'status': 'none'}),
        ]);
      final theme = blueHourTheme(brightness);
      await _open(t, wire, theme: theme);
      await _detail(t, 1);
      for (final (label, icon, tone) in [
        ('Check-in: Healthy', Icons.check_circle_outline, ChipTone.success),
        ('Check-in: Late', Icons.schedule_outlined, ChipTone.warning),
        ('Missed check-in', Icons.warning_amber_outlined, ChipTone.warning),
        ('Unknown Supervisor state', Icons.help_outline, ChipTone.quiet),
        ('No Supervisor bound', Icons.person_off_outlined, ChipTone.quiet),
      ]) {
        if (label != 'Check-in: Healthy') {
          await refreshVisible(t);
        }
        final chip = find.widgetWithText(StatusChip, label);
        expect(t.widget<StatusChip>(chip).tone, tone);
        expect(
          find.descendant(of: chip, matching: find.byIcon(icon)),
          findsOneWidget,
        );
        final overdue = label == 'Missed check-in';
        expect(
          find.text('Supervisor check-in overdue'),
          overdue ? findsOneWidget : findsNothing,
        );
        expect(
          find.semantics.byLabel(
            'Supervisor health: $label${overdue ? '\nSupervisor check-in overdue' : ''}',
          ),
          findsOne,
        );
      }
    });
  }

  testWidgets(
    'a picker distinguishes all teams, one team and cancellation without reading summaries',
    (t) async {
      final choices = <TeamSelection?>[];
      final wire = _Wire()..replies.addAll([_roster, _roster, _roster]);
      await _open(
        t,
        wire,
        pickTeam: true,
        selectedTeamId: 2,
        onPicked: choices.add,
      );
      final selected = _key('team-2');
      expect(t.getSize(selected).height, greaterThanOrEqualTo(48));
      final roles = BlueHourRoles.of(t.element(selected));
      expect(
        find.descendant(
          of: selected,
          matching: find.byWidgetPredicate(
            (w) => w is Material && w.color == roles.accent,
          ),
        ),
        findsOneWidget,
      );
      expect(
        t.widget<Text>(find.text('Quiet team')).style!.color,
        roles.onAccent,
      );
      expect(
        find.descendant(
          of: _key('team-all'),
          matching: find.byIcon(Icons.check),
        ),
        findsNothing,
      );
      expect(
        find.descendant(of: selected, matching: find.byIcon(Icons.check)),
        findsOneWidget,
      );
      await t.tap(_key('team-all'));
      await t.pumpAndSettle();
      expect(choices.single, isNotNull);
      expect(choices.single!.team, isNull);

      await t.tap(find.text('Open roster'));
      await t.pumpAndSettle();
      await t.tap(_key('team-1'));
      await t.pumpAndSettle();
      expect(choices.last!.team!.id, 1);
      expect(choices.last!.team!.name, _teamName);

      await t.tap(find.text('Open roster'));
      await t.pumpAndSettle();
      await t.pageBack();
      await t.pumpAndSettle();
      expect(choices.last, isNull);
      expect(wire.visits.map((u) => u.path), [_path, _path, _path]);
    },
  );

  testWidgets('a slow first selection cannot replace a second team’s report', (
    t,
  ) async {
    final slow = Completer<FactoryResponse>();
    final second = Completer<FactoryResponse>();
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        _summary(1, _observation(note: 'First report')),
        slow.future,
        second.future,
      ]);
    await _open(t, wire);
    expect(wire.visits.map((u) => u.path), [_path]);
    await _detail(t, 1);
    expect(find.text('First report'), findsOneWidget);
    await chooseOverflow(t, 'Refresh');
    await t.pump();
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    await _detail(t, 2);
    expect(find.widgetWithText(AppBar, 'Quiet team'), findsOneWidget);
    expect(find.text('First report'), findsNothing);
    expect(wire.visits.where((u) => u.path == '$_path/2/summary'), isEmpty);
    slow.complete(_summary(1, _observation()));
    await t.pump();
    expect(find.text(_report), findsNothing);
    second.complete(_summary(2, _observation(note: 'Second report')));
    await t.pumpAndSettle();
    expect(find.text(_report), findsNothing);
    expect(find.text('Second report'), findsOneWidget);
    expect(wire.visits.map((u) => u.path), [
      _path,
      '$_path/1/summary',
      '$_path/1/summary',
      '$_path/2/summary',
    ]);
    expect(wire.visits.any((u) => u.hasQuery), isFalse);
  });

  testWidgets(
    'literal names and reports, local times, and controller health survive a failed refresh',
    (t) async {
      final now = t.binding.clock.now().toUtc();
      final checked = now.subtract(const Duration(minutes: 6)).toIso8601String();
      final next = now.add(const Duration(minutes: 14)).toIso8601String();
      final wire = _Wire()
        ..replies.addAll([
          _roster,
          _summary(1, _observation(checked: checked, next: next)),
          const FactoryResponse(503, []),
          _summary(1, _observation(status: 'late', note: null)),
          const FactoryResponse(404, []),
        ]);
      await _open(t, wire);
      await _detail(t, 1);
      expect(find.widgetWithText(AppBar, _teamName), findsOneWidget);
      for (final literal in [_actor, _report]) {
        expect(t.widget<Text>(find.text(literal)).data, literal);
      }
      for (final (instant, relative) in [(checked, '6m ago'), (next, 'in 14m')]) {
        final absolute = _expectedLocal(t.element(_key('team-detail')), instant);
        expect(find.text(relative), findsOneWidget);
        await t.ensureVisible(find.text(relative));
        await t.pumpAndSettle();
        expect(find.byTooltip(absolute), findsOneWidget);
        expect(
          find.semantics.byLabel(RegExp(RegExp.escape(absolute))),
          findsOne,
        );
      }
      // The dates can be below the fold. A pull-to-refresh starts at the top.
      Scrollable.of(t.element(find.text(_actor))).position.jumpTo(0);
      await t.pumpAndSettle();
      // The client presents the controller's health; the clock formats text only.
      expect(find.text('Check-in: Healthy'), findsOneWidget);
      expect(find.text('Supervisor check-in overdue'), findsNothing);
      final detailStamp = find.descendant(
        of: _key('team-detail'),
        matching: find.byWidgetPredicate(
          (w) =>
              w is Tooltip &&
              (w.message ?? '').startsWith('Last successful read:'),
        ),
      );
      expect(
        find.descendant(of: detailStamp, matching: find.text('Read just now')),
        findsOneWidget,
      );
      final lastGood = t.widget<Tooltip>(detailStamp).message;
      await _pull(t, 'team-detail');
      expect(find.text('Stale · refresh failed'), findsOneWidget);
      expect(find.text(_report), findsOneWidget);
      expect(find.text('Missed check-in'), findsNothing);
      expect(t.widget<Tooltip>(detailStamp).message, lastGood);
      await t.tap(find.text('Retry'));
      await t.pumpAndSettle();
      expect(find.text('Stale · refresh failed'), findsNothing);
      expect(find.text('Check-in: Late'), findsOneWidget);
      expect(find.text('Supervisor check-in overdue'), findsNothing);
      expect(find.text('No report provided'), findsOneWidget);
      await refreshVisible(t);
      expect(find.text('Team no longer available'), findsOneWidget);
      expect(find.text('Retry'), findsNothing);
      expect(find.text('Check-in: Late'), findsNothing);
      expect(detailStamp, findsNothing);
      final reads = wire.visits.length;
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.length, reads);
      expect(
        wire.visits
            .skip(1)
            .every((u) => u.path == '$_path/1/summary' && !u.hasQuery),
        isTrue,
      );
    },
  );

  for (final (field, value) in [
    ('status', 'delegated'),
    ('attention', 'follow-up requested'),
  ]) {
    testWidgets('unknown $field keeps team details and the literal report', (
      t,
    ) async {
      final wire = _Wire()
        ..replies.addAll([
          _roster,
          _summary(1, {..._observation(), field: value}),
        ]);
      await _open(t, wire);
      await _detail(t, 1);
      expect(find.text('Unknown Supervisor state'), findsOneWidget);
      expect(find.widgetWithText(AppBar, _teamName), findsOneWidget);
      expect(find.text(_actor), findsOneWidget);
      expect(t.widget<Text>(find.text(_report)).data, _report);
      expect(find.text('Team summary unavailable'), findsNothing);
      expect(find.text('Check-in: Healthy'), findsNothing);
    });
  }

  testWidgets(
    'missing, unbound, never checked, missing due time and missed are distinct',
    (t) async {
      final wire = _Wire()
        ..replies.addAll([
          _roster,
          const FactoryResponse(503, []),
          _summary(1),
          _summary(1, {'status': 'none', 'grace_seconds': 60}),
          _summary(
            1,
            _observation(status: 'absent', checked: null, next: null),
          ),
          _summary(1, _observation(status: 'absent', next: null)),
          _summary(
            1,
            _observation(
              status: 'absent',
              attention: 'Supervisor check-in overdue',
            ),
          ),
        ]);
      await _open(t, wire);
      await _detail(t, 1);
      expect(find.text('Team summary unavailable'), findsOneWidget);
      expect(find.text('No Supervisor observation reported'), findsNothing);
      const labels = [
        'No Supervisor observation reported',
        'No Supervisor bound',
        'No check-in recorded',
        'No next check-in reported',
        'Missed check-in',
      ];
      for (final current in labels) {
        await refreshVisible(t);
        for (final label in labels) {
          expect(
            find.text(label),
            label == current ? findsOneWidget : findsNothing,
          );
        }
        expect(
          find.text('Supervisor check-in overdue'),
          current == 'Missed check-in' ? findsOneWidget : findsNothing,
        );
        expect(find.text('Stale · refresh failed'), findsNothing);
      }
    },
  );

  testWidgets(
    'roster errors do not imply an empty roster; refresh retains then replaces rows',
    (t) async {
      final wire = _Wire()
        ..replies.addAll([
          const FactoryResponse(503, []),
          _roster,
          const FactoryResponse(503, []),
          _ok({'presets': []}),
          _roster,
        ]);
      await _open(t, wire);
      expect(find.text('Team roster unavailable'), findsOneWidget);
      expect(find.text('No saved teams'), findsNothing);
      await t.tap(find.text('Retry'));
      await t.pumpAndSettle();
      expect(find.text(_teamName), findsOneWidget);
      expect(find.text('Autonomy on · Dispatch not paused · 1 member'), findsOneWidget);
      expect(find.text('Autonomy unknown · Pause status unknown · Member count unknown'), findsOneWidget);
      expect(find.text('Release engineering'), findsOneWidget);
      await refreshVisible(t);
      expect(find.text('Stale · refresh failed'), findsOneWidget);
      expect(find.text(_teamName), findsOneWidget);
      await refreshVisible(t);
      expect(find.text('Stale · refresh failed'), findsNothing);
      expect(find.text(_teamName), findsNothing);
      expect(find.text('No saved teams'), findsOneWidget);
      await t.tap(find.text('Refresh'));
      await t.pumpAndSettle();
      expect(find.text(_teamName), findsOneWidget);
      expect(wire.visits.length, 5);
    },
  );

  testWidgets('only the first read replaces roster rows with loading', (
    t,
  ) async {
    final first = Completer<FactoryResponse>();
    final next = Completer<FactoryResponse>();
    final wire = _Wire()..replies.addAll([first.future, next.future]);
    await _open(t, wire);
    expect(find.semantics.byLabel('Loading teams'), findsOne);
    expect(find.text('No saved teams'), findsNothing);
    expect(find.text('Retry'), findsNothing);
    first.complete(_roster);
    await t.pumpAndSettle();
    await chooseOverflow(t, 'Refresh');
    expect(find.semantics.byLabel('Loading teams'), findsNothing);
    expect(find.text(_teamName), findsOneWidget);
    next.complete(_ok({'presets': []}));
    await t.pumpAndSettle();
    expect(find.text('No saved teams'), findsOneWidget);
    expect(wire.visits.length, 2);
  });

  testWidgets(
    'only current team route polls and stale roster catches up on pop',
    (t) async {
      final wire = _Wire()
        ..replies.addAll([
          _roster,
          _summary(1, _observation(note: 'Original')),
          _summary(1, _observation(note: 'Changed')),
          _ok({'presets': []}),
        ]);
      await _open(t, wire);
      await _detail(t, 1);
      await t.pump(const Duration(seconds: 30));
      await t.pumpAndSettle();
      expect(find.text('Changed'), findsOneWidget);
      expect(wire.visits.map((u) => u.path), [
        _path,
        '$_path/1/summary',
        '$_path/1/summary',
      ]);
      await t.pageBack();
      await t.pumpAndSettle();
      expect(find.text('No saved teams'), findsOneWidget);
      expect(wire.visits.last.path, _path);
      expect(wire.visits.length, 4);
    },
  );

  testWidgets(
    'team picker pauses in background and resumes once with current rows',
    (t) async {
      final wire = _Wire()
        ..replies.addAll([
          _roster,
          _ok({'presets': []}),
        ]);
      await _open(t, wire, pickTeam: true);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.length, 1);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await t.pumpAndSettle();
      expect(find.text('No saved teams'), findsOneWidget);
      expect(wire.visits.map((u) => u.path), [_path, _path]);
      await t.tap(_key('team-all'));
      await t.pumpAndSettle();
      await t.pump(const Duration(minutes: 2));
      expect(wire.visits.length, 2);
    },
  );

  final viewport = ValueVariant<Size>({
    const Size(320, 640),
    const Size(740, 360),
  });
  testWidgets(
    'team and Supervisor fields remain grouped and reachable at 200%',
    (t) async {
      await t.binding.setSurfaceSize(viewport.currentValue);
      addTearDown(() => t.binding.setSurfaceSize(null));
      final semantics = t.ensureSemantics();
      try {
        final wire = _Wire()
          ..replies.addAll([_roster, _summary(1, _observation())]);
        await _open(t, wire, textScale: 2);
        await t.scrollUntilVisible(_key('team-1').hitTestable(), 100);
        expect(find.semantics.byLabel(RegExp('^${RegExp.escape(_teamName)}\\nTeam #1')), findsOne);
        await _detail(t, 1);
        await t.pumpAndSettle();
        expect(_key('team-detail'), findsOneWidget);
        expect(find.semantics.byLabel(_teamName), findsOne);
        for (final (text, label) in [
          ('Check-in: Healthy', 'Supervisor health: Check-in: Healthy'),
          (_actor, 'Bound actor\n$_actor\nActor #3'),
          (_report, 'Last report\n$_report'),
        ]) {
          await t.scrollUntilVisible(
            find.text(text),
            100,
            scrollable: find.descendant(
              of: _key('team-detail'),
              matching: find.byType(Scrollable),
            ),
          );
          await t.pumpAndSettle();
          expect(find.semantics.byLabel(label), findsOne);
        }
        expect(t.takeException(), isNull);
      } finally {
        semantics.dispose();
      }
    },
    variant: viewport,
  );

  testWidgets('a team route inherits backoff with or without a cached read', (t) async {
    final wire = _Wire()
      ..replies.addAll([
        _roster,
        _summary(1, _observation()),
        const FactoryResponse(429, [], retryAfter: '60'),
      ]);
    await _open(t, wire);
    await _detail(t, 1);
    await refreshVisible(t);
    await t.tap(_key('open-team-members'));
    await t.pumpAndSettle();
    expect(find.text('Reads paused'), findsOneWidget);
    expect(find.textContaining('Rate limited.'), findsOneWidget);
    expect(find.byType(ReadSkeleton), findsNothing);
    expect(t.widget<FilledButton>(find.widgetWithText(FilledButton, 'Retry')).onPressed, isNull);
    await t.pageBack();
    await t.pumpAndSettle();
    await t.pageBack();
    await t.pumpAndSettle();
    expect(find.text(_teamName), findsOneWidget);
    expect(find.byType(ReadStaleBanner), findsOneWidget);
    expect(t.widget<TextButton>(find.widgetWithText(TextButton, 'Retry')).onPressed, isNull);
    expect(wire.visits.map((uri) => uri.path), [_path, '$_path/1/summary', '$_path/1/summary']);
  });

  for (final detail in [false, true]) {
    for (final popped in [false, true]) {
      testWidgets(
        '401 is forwarded from ${popped ? 'popped' : 'active'} ${detail ? 'detail' : 'roster'} refresh',
        (t) async {
          final slow = Completer<FactoryResponse>();
          final wire = _Wire()
            ..replies.addAll([
              _roster,
              if (detail) _summary(1, _observation()),
              slow.future,
            ]);
          var authCalls = 0;
          await _open(t, wire, onAuth: () => authCalls++);
          if (detail) await _detail(t, 1);
          await chooseOverflow(t, 'Refresh');
          await t.pump();
          if (popped) {
            await t.binding.handlePopRoute();
            await t.pumpAndSettle();
          }
          slow.complete(const FactoryResponse(401, []));
          await t.pumpAndSettle();
          expect(authCalls, 1);
          if (!popped) {
            expect(find.text(_report), findsNothing);
            expect(find.text(_teamName), findsNothing);
            expect(find.text('Retry'), findsNothing);
            await expectRefreshDisabled(t);
          }
          if (!popped || !detail) {
            await t.pump(const Duration(minutes: 5));
            expect(wire.visits.length, detail ? 3 : 2);
          }
        },
      );
    }

    testWidgets(
      '${detail ? 'detail' : 'roster'} suppresses reads during backoff and refreshes once at expiry',
      (t) async {
        final due = t.binding.clock.now().toUtc().add(const Duration(seconds: 45));
        final success = detail
            ? _summary(1, _observation(next: due.toIso8601String()))
            : _roster;
        final wire = _Wire()
          ..replies.addAll([
            if (detail) _roster,
            success,
            const FactoryResponse(429, [], retryAfter: '60'),
            success,
          ]);
        await _open(t, wire);
        if (detail) await _detail(t, 1);
        final listKey = detail ? 'team-detail' : 'teams-roster';
        final deadline = t.binding.clock.now().add(const Duration(minutes: 1));
        await refreshVisible(t);
        final count = wire.visits.length;
        if (detail) expect(find.text('in 1m'), findsOneWidget);
        expect(
          find.textContaining('Rate limited. Try again at '),
          findsOneWidget,
        );
        final retry = find.widgetWithText(TextButton, 'Retry');
        expect(t.widget<TextButton>(retry).onPressed, isNull);
        await t.tap(retry);
        await expectRefreshDisabled(t);
        await _pull(t, listKey);
        expect(wire.visits.length, count);
        await t.pump(
          deadline.difference(t.binding.clock.now()) -
              const Duration(seconds: 1),
        );
        expect(wire.visits.length, count);
        if (detail) {
          expect(find.text('just now'), findsOneWidget);
          expect(find.text('Check-in: Healthy'), findsOneWidget);
        }
        await t.pump(const Duration(seconds: 2));
        await t.pumpAndSettle();
        expect(wire.visits.length, count + 1);
        expect(find.byType(ReadStaleBanner), findsNothing);
      },
    );
  }

  Map<String, Object?> console([Map<String, Object?> changes = const {}]) => {
    'id': 7,
    'actor_id': 3,
    'preset_id': 1,
    'state': 'running',
    'my_role': 'type',
    ...changes,
  };
  FactoryResponse answer(Object? body, [int status = 200]) =>
      FactoryResponse(status, utf8.encode(jsonEncode(body)));

  Future<_Wire> openTeam(
    WidgetTester t,
    List<FactoryResponse> consoles, {
    VoidCallback? onAuth,
  }) async {
    final wire = _Wire()
      ..replies.addAll([_roster, _summary(1, _observation())])
      ..consoles.addAll(consoles);
    await _open(t, wire, onAuth: onAuth);
    await _detail(t, 1);
    return wire;
  }

  for (final (role, shown) in [('type', 'Owner'), ('watch', 'Watch only')]) {
    testWidgets('shows the Supervisor session of a $role role', (t) async {
      final waiting = {
        'waiting_input': {'reason': 'question', 'since': '2026-12-23T10:00:00'},
      };
      await openTeam(t, [
        answer([console({'my_role': role})]),
        answer(console({'my_role': role, ...waiting})),
      ]);

      expect(find.text('State: Running'), findsOneWidget);
      expect(find.text('Role: $shown'), findsOneWidget);
      expect(find.text('Waiting for input · question'), findsOneWidget);
      final since = compactLocalTime(
        t.element(find.text('State: Running')),
        DateTime.utc(2026, 12, 23, 10),
      );
      expect(find.text('Since $since'), findsOneWidget);
    });
  }

  for (final (state, offered) in [('running', 1), ('stopped', 0)]) {
    testWidgets('a $state session offers $offered terminal to watch', (t) async {
      const privacy = MethodChannel('synth_mobile/privacy');
      final messenger = t.binding.defaultBinaryMessenger;
      messenger.setMockMethodCallHandler(privacy, (_) async => true);
      addTearDown(() => messenger.setMockMethodCallHandler(privacy, null));
      final wire = await openTeam(t, [
        answer([console({'state': state})]),
        answer(console({'state': state})),
      ]);

      expect(find.text('Watch terminal'), findsNWidgets(offered));
      if (offered == 0) return;
      await t.ensureVisible(find.text('Watch terminal'));
      await t.pumpAndSettle();
      await t.tap(find.text('Watch terminal'));
      await t.pumpAndSettle();
      expect(find.byType(TerminalScreen), findsOneWidget);
      // The watch asks for the session that this page shows.
      expect(
        wire.consoleVisits,
        contains('/api/v1/supervisor-sessions/7/terminal-ticket?purpose=watch'),
      );
    });
  }

  for (final (name, reply, title, message) in [
    (
      'sign-in is off',
      answer({'detail': 'supervisor_sessions_require_signin'}, 409),
      'Supervisor sessions need sign-in',
      'Turn on sign-in on the controller. Then sign in on this phone.',
    ),
    (
      'the read fails',
      answer(null, 503),
      'Supervisor session unavailable',
      'Refresh to read it again.',
    ),
    (
      'the read is refused',
      answer({'detail': 'signin_required'}, 403),
      'Supervisor session unavailable',
      'Not allowed · signin_required',
    ),
    (
      'there is none',
      answer(<Object?>[]),
      'No Supervisor session',
      'This team has no session that you can see.',
    ),
  ]) {
    testWidgets('keeps the team summary when $name', (t) async {
      await openTeam(t, [reply]);

      expect(find.text(title), findsOneWidget);
      expect(find.text(message), findsOneWidget);
      expect(find.text('Check-in: Healthy'), findsOneWidget);
    });
  }

  testWidgets('a 401 from the session read asks for sign-in', (t) async {
    var asked = 0;
    await openTeam(t, [answer(null, 401)], onAuth: () => asked++);

    expect(asked, 1);
    expect(find.text('Check-in: Healthy'), findsNothing);
  });

  testWidgets('a rate limit on the session read pauses reads', (t) async {
    await openTeam(t, [answer(null, 429)]);

    expect(find.text('Reads paused'), findsOneWidget);
    expect(find.text('Supervisor session unavailable'), findsNothing);
  });
}
