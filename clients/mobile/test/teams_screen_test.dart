import 'dart:async';
import 'dart:collection';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/teams_screen.dart';

const _path = '/api/v1/agent-teams/presets';
const _teamName = '[Crew](https://example.test/crew)';
const _actor = '<b>Sam</b> https://example.test/sam';
const _report = '**Queue clear**\n[issue](https://example.test/1)';
const _checked = '2001-02-03T08:12:34.123456+05:30';
const _next = '2001-02-03T09:00:00+05:30';

final class _Wire implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse>>();
  final visits = <Uri>[];

  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) async {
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
    {'id': 1, 'name': _teamName},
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
}) async {
  final client = FactoryClient(transport: wire, now: t.binding.clock.now);
  await t.pumpWidget(
    MaterialApp(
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
    ),
  );
  await t.tap(find.text('Open roster'));
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
  await t.pump();
}

Future<void> _detail(WidgetTester t, int id) async {
  await t.tap(_key('team-$id'));
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
  await t.pump();
}

Future<void> _refresh(WidgetTester t, String key) async {
  await t.tap(_key(key));
  await t.pumpAndSettle();
}

Future<void> _pull(WidgetTester t, String key) async {
  await t.drag(_key(key), const Offset(0, 360));
  await t.pumpAndSettle();
}

String _expectedLocal(String instant) {
  final local = DateTime.parse(instant).toLocal();
  String two(int v) => v.toString().padLeft(2, '0');
  final offset = local.timeZoneOffset;
  return '${local.year}-${two(local.month)}-${two(local.day)} '
      '${two(local.hour)}:${two(local.minute)}:${two(local.second)} '
      'UTC${offset.isNegative ? '-' : '+'}${two(offset.inHours.abs())}:'
      '${two(offset.inMinutes.abs() % 60)}';
}

void main() {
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
      final roles = BlueHourRoles.of(t.element(_key('team-detail')));
      final neutral = theme.colorScheme.surfaceContainerHighest;
      final onNeutral = theme.colorScheme.onSurfaceVariant;
      for (final (label, fill, ink) in [
        ('Check-in: Healthy', roles.success, roles.onSuccess),
        ('Check-in: Late', roles.warning, roles.onWarning),
        ('Missed check-in', roles.warning, roles.onWarning),
        ('Unknown Supervisor state', neutral, onNeutral),
        ('No Supervisor bound', neutral, onNeutral),
      ]) {
        if (label != 'Check-in: Healthy') {
          await _refresh(t, 'team-detail-refresh');
        }
        final badge = t.widget<Badge>(find.widgetWithText(Badge, label));
        expect((badge.backgroundColor, badge.textColor), (fill, ink));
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
      final tile = t.widget<ListTile>(selected);
      final roles = BlueHourRoles.of(t.element(selected));
      expect(tile.selected, isTrue);
      expect(
        (tile.selectedTileColor, tile.selectedColor),
        (roles.accent, roles.onAccent),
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
    await t.tap(_key('team-detail-refresh'));
    await t.pump();
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    await _detail(t, 2);
    expect(t.widget<Text>(_key('team-detail-name')).data, 'Quiet team');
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
      final wire = _Wire()
        ..replies.addAll([
          _roster,
          _summary(1, _observation()),
          const FactoryResponse(503, []),
          _summary(1, _observation(status: 'late', note: null)),
          const FactoryResponse(404, []),
        ]);
      await _open(t, wire);
      await _detail(t, 1);
      expect(t.widget<Text>(_key('team-detail-name')).data, _teamName);
      for (final literal in [_actor, _report]) {
        expect(t.widget<Text>(find.text(literal)).data, literal);
      }
      expect(find.text(_expectedLocal(_checked)), findsOneWidget);
      expect(find.text(_expectedLocal(_next)), findsOneWidget);
      // These deadlines are long past; a healthy controller report stays healthy.
      expect(find.text('Check-in: Healthy'), findsOneWidget);
      expect(find.text('Supervisor check-in overdue'), findsNothing);
      final detailStamp = find.descendant(
        of: _key('team-detail'),
        matching: find.textContaining('Last successful read:'),
      );
      final lastGood = t.widget<Text>(detailStamp).data;
      await _pull(t, 'team-detail');
      expect(find.text('Stale · refresh failed'), findsOneWidget);
      expect(find.text(_report), findsOneWidget);
      expect(find.text('Missed check-in'), findsNothing);
      expect(t.widget<Text>(detailStamp).data, lastGood);
      await _refresh(t, 'team-detail-refresh');
      expect(find.text('Stale · refresh failed'), findsNothing);
      expect(find.text('Check-in: Late'), findsOneWidget);
      expect(find.text('Supervisor check-in overdue'), findsNothing);
      expect(find.text('No report provided'), findsOneWidget);
      await _refresh(t, 'team-detail-refresh');
      expect(find.text('Team no longer available'), findsOneWidget);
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
      expect(t.widget<Text>(_key('team-detail-name')).data, _teamName);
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
        await _refresh(t, 'team-detail-refresh');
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
        ]);
      await _open(t, wire);
      expect(find.text('Team roster unavailable'), findsOneWidget);
      expect(find.text('No saved teams'), findsNothing);
      await _pull(t, 'teams-roster');
      expect(find.text(_teamName), findsOneWidget);
      await _refresh(t, 'teams-refresh');
      expect(find.text('Stale · refresh failed'), findsOneWidget);
      expect(find.text(_teamName), findsOneWidget);
      await _refresh(t, 'teams-refresh');
      expect(find.text('Stale · refresh failed'), findsNothing);
      expect(find.text(_teamName), findsNothing);
      expect(find.text('No saved teams'), findsOneWidget);
    },
  );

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

  testWidgets(
    'team and Supervisor fields remain grouped and reachable in landscape at 200%',
    (t) async {
      await t.binding.setSurfaceSize(const Size(740, 360));
      addTearDown(() => t.binding.setSurfaceSize(null));
      final semantics = t.ensureSemantics();
      try {
        final wire = _Wire()
          ..replies.addAll([_roster, _summary(1, _observation())]);
        await _open(t, wire, textScale: 2);
        await t.scrollUntilVisible(_key('team-1').hitTestable(), 100);
        expect(find.semantics.byLabel('$_teamName\nTeam #1'), findsOne);
        await _detail(t, 1);
        await t.pumpAndSettle();
        expect(_key('team-detail'), findsOneWidget);
        expect(find.semantics.byLabel('$_teamName\nTeam #1'), findsOne);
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
  );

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
          final refreshKey = detail ? 'team-detail-refresh' : 'teams-refresh';
          await t.tap(_key(refreshKey));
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
            expect(t.widget<IconButton>(_key(refreshKey)).onPressed, isNull);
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
        final success = detail ? _summary(1, _observation()) : _roster;
        final wire = _Wire()
          ..replies.addAll([
            if (detail) _roster,
            success,
            const FactoryResponse(429, [], retryAfter: '60'),
            success,
          ]);
        await _open(t, wire);
        if (detail) await _detail(t, 1);
        final refreshKey = detail ? 'team-detail-refresh' : 'teams-refresh';
        final listKey = detail ? 'team-detail' : 'teams-roster';
        final deadline = t.binding.clock.now().add(const Duration(minutes: 1));
        await _refresh(t, refreshKey);
        final count = wire.visits.length;
        expect(
          find.textContaining('Rate limited. Try again at '),
          findsOneWidget,
        );
        expect(find.text('Stale · refresh failed'), findsOneWidget);
        expect(t.widget<IconButton>(_key(refreshKey)).onPressed, isNull);
        await t.tap(_key(refreshKey));
        await _pull(t, listKey);
        expect(wire.visits.length, count);
        await t.pump(
          deadline.difference(t.binding.clock.now()) -
              const Duration(seconds: 1),
        );
        expect(wire.visits.length, count);
        await t.pump(const Duration(seconds: 2));
        await t.pumpAndSettle();
        expect(wire.visits.length, count + 1);
        expect(find.text('Stale · refresh failed'), findsNothing);
      },
    );
  }
}
