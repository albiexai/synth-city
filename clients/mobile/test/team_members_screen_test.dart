import 'dart:async';
import 'dart:collection';
import 'dart:convert';
import 'dart:ui' show SemanticsAction;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/teams_screen.dart';

import 'overflow_actions.dart';

const _path = '/api/v1/agent-teams/presets';
const _name = '[Pat](https://example.test)';
const _role = '<b>Reviewer</b>';
const _private = 'NEVER_DISPLAY_THIS';
const _sessions = '/api/v1/supervisor-sessions';

FactoryResponse _ok(Map<String, Object?> data) =>
    FactoryResponse(200, utf8.encode(jsonEncode(data)));

FactoryResponse _members(int id, List<Map<String, Object?>> slots) =>
    _ok({'id': id, 'description': _private, 'slots': slots});

const _rosterNames = {1: 'First team', 2: 'Second team'};

final class _Wire implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse>>();
  final paths = <String>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    paths.add(uri.path);
    if (uri.path == _path) {
      return _ok({
        'presets': [
          for (final entry in _rosterNames.entries)
            {'id': entry.key, 'name': entry.value},
        ],
      });
    }
    if (uri.path.endsWith('/summary')) {
      return _ok({'preset_id': int.parse(uri.pathSegments[4])});
    }
    // The team page reads the Supervisor sessions after its summary.
    if (uri.path == _sessions) return FactoryResponse(200, utf8.encode('[]'));
    return replies.removeFirst();
  }

  @override
  void close() {}
}

Future<void> _open(
  WidgetTester t,
  _Wire wire, {
  double textScale = 1,
  VoidCallback? onAuth,
}) async {
  final client = FactoryClient(transport: wire, now: t.binding.clock.now);
  await t.pumpWidget(
    MaterialApp(
      builder: (context, child) => MediaQuery(
        data: MediaQuery.of(
          context,
        ).copyWith(textScaler: TextScaler.linear(textScale)),
        child: child!,
      ),
      home: TeamsScreen(
        client: client,
        origin: Uri.parse('https://factory.test'),
        onSignInRequired: onAuth ?? () => fail('Unexpected rejection'),
      ),
    ),
  );
  await t.pumpAndSettle();
}

Future<void> _select(WidgetTester t, int id) async {
  final team = find.byKey(ValueKey('team-$id'));
  // At double text size a roster card can be taller than the viewport.
  // Aim at its visible name instead of the offscreen centre of the card.
  final title = find.descendant(of: team, matching: find.text(_rosterNames[id]!));
  await t.scrollUntilVisible(title.hitTestable(), 100);
  await t.tap(title);
  await t.pumpAndSettle();
}

Future<void> _showMembers(WidgetTester t) async {
  await t.scrollUntilVisible(find.text('Team members'), 160);
  await t.tap(find.text('Team members'));
  await t.pump();
  await t.pump(const Duration(milliseconds: 400));
  await t.pump();
}

void main() {
  testWidgets('reads only the visible team route and polls members on demand', (
    t,
  ) async {
    final pending = Completer<FactoryResponse>();
    final wire = _Wire()
      ..replies.addAll([
        pending.future,
        _members(1, [
          {'display_name': 'New arrival'},
        ]),
      ]);
    await _open(t, wire);
    expect(wire.paths, [_path]);
    await _select(t, 1);
    expect(wire.paths, [_path, '$_path/1/summary', _sessions]);
    expect(find.semantics.byLabel('Team members'), findsOne);
    await _showMembers(t);
    expect(find.semantics.byLabel('Loading team members'), findsOne);
    expect(find.text('No team members'), findsNothing);
    pending.complete(_members(1, []));
    await t.pumpAndSettle();
    expect(find.text('No team members'), findsOneWidget);
    await t.pump(const Duration(seconds: 30));
    await t.pumpAndSettle();
    expect(find.text('New arrival'), findsOneWidget);
    final team = [_path, '$_path/1/summary', _sessions];
    expect(wire.paths, [...team, '$_path/1', '$_path/1']);
    await t.pageBack();
    await t.pumpAndSettle();
    await t.pump(const Duration(seconds: 30));
    await t.pumpAndSettle();
    expect(wire.paths.last, _sessions);
    expect(wire.paths.where((p) => p == '$_path/1'), hasLength(2));
  });

  testWidgets('members remain literal, grouped and readable at 200%', (
    t,
  ) async {
    await t.binding.setSurfaceSize(const Size(320, 640));
    addTearDown(() => t.binding.setSurfaceSize(null));
    final wire = _Wire()
      ..replies.add(
        _members(2, [
          {
            'display_name': _name,
            'role': _role,
            'provider': 'codex-cli',
            'repo_path': _private,
            'bootstrap_prompt': _private,
            'launch_options': {
              'model': 'test-model',
              'reasoning_effort': 'high',
              'env': {'API_KEY': _private},
            },
          },
          {'provider': '$_private-provider'},
        ]),
      );
    await _open(t, wire, textScale: 2);
    await _select(t, 2);
    await _showMembers(t);
    final list = find.byKey(const ValueKey('team-members'));
    final scroll = find.descendant(of: list, matching: find.byType(Scrollable));
    for (final (name, role, harness, model, effort) in [
      (_name, _role, 'Codex CLI', 'test-model', 'high'),
      ('Unknown', 'Unknown', 'Unknown', 'Not reported', 'Not reported'),
    ]) {
      await t.scrollUntilVisible(find.text(name), 100, scrollable: scroll);
      await t.pumpAndSettle();
      expect(
        find.semantics.byLabel(
          'Name: $name\nRole: $role\nHarness: $harness\nModel: $model\nEffort: $effort',
        ),
        findsOne,
      );
      for (final label in [
        'Role: $role',
        'Harness: $harness',
        'Model: $model',
        'Effort: $effort',
      ]) {
        final field = find.text(label);
        await t.ensureVisible(field);
        expect(field, findsOneWidget);
      }
      expect(find.textContaining(_private), findsNothing);
      expect(find.semantics.byLabel(RegExp(_private)), findsNothing);
    }
    expect(t.takeException(), isNull);
  });

  testWidgets('only a verified slot opens the protected read-only viewer', (
    t,
  ) async {
    final wire = _Wire()
      ..replies.add(
        _members(2, [
          {'display_name': 'Other team', 'id': 86, 'preset_id': 1},
          {'display_name': 'Reviewer', 'id': 87, 'preset_id': 2},
        ]),
      );
    const channel = MethodChannel('synth_mobile/privacy');
    final messenger = t.binding.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(channel, (_) async => false);
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
    await _open(t, wire);
    await _select(t, 2);
    await _showMembers(t);
    await t.tap(find.text('Other team'));
    await t.pumpAndSettle();
    expect(find.text('Team members'), findsOneWidget);
    final action = find.byKey(const ValueKey('watch-member-terminal-87'));
    await t.ensureVisible(action);
    final semantics = t.getSemantics(action).getSemanticsData();
    expect(semantics.hasAction(SemanticsAction.tap), isTrue);
    expect(semantics.label, contains('Reviewer'));
    expect(semantics.hint, contains('read-only terminal'));
    await t.tap(action);
    await t.pumpAndSettle();
    expect(
      find.text(
        'Screen protection is unavailable. The terminal was not opened.',
      ),
      findsOneWidget,
    );
    await t.pageBack();
    await t.pumpAndSettle();
    expect(find.text('Reviewer'), findsOneWidget);
  });

  testWidgets('switching teams rejects mismatches; removal clears rows', (
    t,
  ) async {
    final wire = _Wire()
      ..replies.addAll([
        _members(1, [
          {'display_name': 'First member'},
        ]),
        _members(1, [
          {'display_name': 'Wrong team member'},
        ]),
        _members(2, [
          {'display_name': 'Second member'},
        ]),
        const FactoryResponse(503, []),
        const FactoryResponse(404, []),
      ]);
    await _open(t, wire);
    await _select(t, 1);
    await _showMembers(t);
    expect(find.text('First member'), findsOneWidget);
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    await _select(t, 2);
    await _showMembers(t);
    expect(wire.paths.last, '$_path/2');
    expect(find.text('First member'), findsNothing);
    expect(find.text('Wrong team member'), findsNothing);
    expect(find.text('Team members unavailable'), findsOneWidget);
    expect(find.text('No team members'), findsNothing);
    await t.tap(find.text('Retry'));
    await t.pumpAndSettle();
    expect(find.text('Second member'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Stale · refresh failed'), findsOneWidget);
    expect(find.text('Second member'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Team no longer available'), findsOneWidget);
    expect(find.text('Second member'), findsNothing);
    expect(find.text('Retry'), findsNothing);
    final reads = wire.paths.length;
    await t.pump(const Duration(minutes: 2));
    expect(wire.paths, hasLength(reads));
  });

  testWidgets('rejected refresh clears both member rows and the team heading', (
    t,
  ) async {
    final wire = _Wire()
      ..replies.addAll([
        _members(1, [
          {'display_name': 'Private member', 'id': 95, 'preset_id': 1},
        ]),
        const FactoryResponse(401, []),
      ]);
    var rejections = 0;
    await _open(t, wire, onAuth: () => rejections++);
    await _select(t, 1);
    await _showMembers(t);
    expect(find.text('Private member'), findsOneWidget);
    final action = find.byKey(const ValueKey('watch-member-terminal-95'));
    expect(action, findsOneWidget);
    await refreshVisible(t);
    expect(rejections, 1);
    expect(find.text('Private member'), findsNothing);
    expect(action, findsNothing);
    expect(find.text('First team'), findsNothing);
    final reads = wire.paths.length;
    await t.pump(const Duration(minutes: 2));
    expect(wire.paths, hasLength(reads));
  });
}
