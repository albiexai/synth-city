import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/app_version.g.dart';
import 'package:synth_mobile/main.dart' as app;
import 'package:synth_mobile/relative_time.dart' show compactLocalTime;

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  testWidgets('Android refuses unsafe external links at the channel boundary', (
    tester,
  ) async {
    const channel = MethodChannel('synth_mobile/github');
    for (final argument in <Object?>[
      'http://github.com/example-org/sample-app/issues/102',
      'https://github.com.evil.example/example-org/sample-app/issues/102',
      'https://user@github.com/example-org/sample-app/issues/102',
      'https://github.com:443/example-org/sample-app/issues/102',
      'https://github.com:/example-org/sample-app/issues/102',
      'intent://github.com/example-org/sample-app/issues/102',
      'file:///example',
      'content://github.com/example',
      102,
      null,
    ]) {
      expect(
        await channel.invokeMethod<bool>('openExternal', argument),
        isFalse,
        reason: 'Rejected argument: $argument',
      );
    }
  });

  testWidgets('renders the disposable controller counts over adb reverse', (
    tester,
  ) async {
    // The host reads these from its isolated instance, not a fixture or the app.
    const expected = String.fromEnvironment('EXPECTED_COUNTS');
    expect(
      expected,
      isNotEmpty,
      reason: 'Supply counts from the disposable instance (see README).',
    );
    final counts = jsonDecode(expected) as Map<String, dynamic>;
    app.main();
    // A settled skeleton is not proof that the real controller has replied.
    for (var i = 0; i < 80 && find.text('Needs you').evaluate().isEmpty; i++) {
      await tester.pump(const Duration(milliseconds: 100));
    }
    expect(find.text('Needs you'), findsOneWidget);
    const factoryName = String.fromEnvironment('EXPECTED_FACTORY');
    expect(factoryName, isNotEmpty);
    final identity = find.text(factoryName);
    for (var i = 0; i < 50 && identity.evaluate().isEmpty; i++) {
      await tester.pump(const Duration(milliseconds: 100));
    }
    expect(identity, findsOneWidget);
    expect(find.text('http://127.0.0.1:18765'), findsOneWidget);
    final observed = find.byWidgetPredicate(
      (w) => w is Tooltip && (w.message ?? '').startsWith('Observation time:'),
    );
    expect(observed, findsOneWidget);
    for (final category in [
      'attention',
      'review',
      'active',
      'queued',
      'split',
      'waiting',
      'deferred',
      'finished',
      if ((counts['unknown'] ?? 0) > 0) 'unknown',
    ]) {
      final value = find.byKey(ValueKey('count-$category'));
      await tester.scrollUntilVisible(value, 180);
      expect(tester.widget<Text>(value).data, '${counts[category] ?? 0}');
    }
    await tester.ensureVisible(find.byKey(const ValueKey('tile-total')));
    expect(find.text('All time · No active campaign'), findsOneWidget);
    expect(find.text('View all ${counts['total']}'), findsOneWidget);
    expect(find.byKey(const ValueKey('nav-overview')), findsOneWidget);

    const version = String.fromEnvironment('EXPECTED_VERSION');
    expect(version, isNotEmpty);
    await tester.tap(find.byTooltip('More options'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('About'));
    await tester.pumpAndSettle();
    expect(find.text('App version $appVersion'), findsOneWidget);
    expect(find.text('Controller version $version'), findsOneWidget);
    await tester.binding.handlePopRoute();
    await tester.pumpAndSettle();

    final deferred = find.byKey(const ValueKey('tile-deferred'));
    await tester.ensureVisible(deferred);
    await tester.pumpAndSettle();
    await tester.tap(deferred.hitTestable());
    await tester.pumpAndSettle();
    expect(
      find.descendant(
        of: find.byKey(const ValueKey('work-category')),
        matching: find.text('Deferred'),
      ),
      findsOneWidget,
    );
  });

  testWidgets('open a counted category, read its live item and return to it', (
    tester,
  ) async {
    // Independent host reads identify the seeded row and the detail to expect.
    final item =
        jsonDecode(const String.fromEnvironment('EXPECTED_ITEM'))
            as Map<String, dynamic>;
    app.main();
    await tester.pumpAndSettle(const Duration(milliseconds: 100));
    final count = find.byKey(ValueKey('count-${item['category']}'));
    await tester.ensureVisible(count);
    await tester.tap(count);
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('work-team')));
    await tester.pumpAndSettle();
    final team = find.byKey(ValueKey('team-${item['teamId']}'));
    expect(
      find.descendant(
        of: team,
        matching: find.text(item['teamName'] as String),
      ),
      findsOneWidget,
    );
    await tester.tap(team);
    await tester.pumpAndSettle();
    expect(
      find.descendant(
        of: find.byKey(const ValueKey('work-team')),
        matching: find.text(item['teamName'] as String),
      ),
      findsOneWidget,
    );
    final row = find.byKey(ValueKey('work-item-${item['id']}'));
    expect(
      find.descendant(
        of: row,
        matching: find.textContaining(item['title'] as String),
      ),
      findsOneWidget,
    );
    await tester.tap(row);
    await tester.pumpAndSettle();
    expect(find.text('Work item'), findsOneWidget);
    expect(find.textContaining(item['title'] as String), findsOneWidget);
    expect(find.text('#${item['issue']}'), findsOneWidget);
    if (item['pr'] case final pr?) {
      expect(find.text('PR #$pr'), findsOneWidget);
    } else {
      expect(find.textContaining('PR #'), findsNothing);
    }
    expect(find.textContaining(item['owner'] as String), findsWidgets);
    // Explore a second destination, then return to the same work detail.
    await tester.tap(find.byKey(const ValueKey('nav-teams')));
    await tester.pumpAndSettle();
    expect(find.byKey(ValueKey('team-${item['teamId']}')), findsOneWidget);
    await tester.tap(find.byKey(const ValueKey('nav-work')));
    await tester.pumpAndSettle();
    expect(find.text(item['title'] as String), findsOneWidget);
    await tester.binding.handlePopRoute();
    await tester.pumpAndSettle();
    expect(row, findsOneWidget);
    expect(ModalRoute.of(tester.element(row))!.isCurrent, isTrue);
    await tester.binding.handlePopRoute();
    await tester.pumpAndSettle();
    // Back restores the Overview scroll position at the originally tapped row;
    // the heading need not be visible on a compact emulator.
    expect(count, findsOneWidget);
    expect(ModalRoute.of(tester.element(count))!.isFirst, isTrue);
    expect(ModalRoute.of(tester.element(count))!.isCurrent, isTrue);
  });

  testWidgets(
    'roster and selected Supervisor agree with independent host reads',
    (tester) async {
      final teams =
          jsonDecode(const String.fromEnvironment('EXPECTED_TEAMS')) as List;
      final supervisor =
          jsonDecode(const String.fromEnvironment('EXPECTED_SUPERVISOR'))
              as Map;
      const bound = int.fromEnvironment('BOUND_TEAM');
      const unbound = int.fromEnvironment('UNBOUND_TEAM');
      app.main();
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('nav-teams')));
      await tester.pumpAndSettle();
      Finder row(int id) => find.byKey(ValueKey('team-$id'));
      for (final team in teams) {
        expect(
          find.descendant(
            of: row(team['id'] as int),
            matching: find.text(team['name'] as String),
          ),
          findsOneWidget,
        );
      }
      await tester.tap(row(bound));
      await tester.pumpAndSettle();
      final boundName = teams.singleWhere((team) => team['id'] == bound)['name'] as String;
      expect(find.widgetWithText(AppBar, boundName), findsOneWidget);

      // The route can settle before the team summary arrives.
      // All Supervisor fields share one timeout.
      final summaryWait = Stopwatch()..start();
      Future<void> waitForField(Finder field) async {
        const timeout = Duration(seconds: 10);
        const step = Duration(milliseconds: 100);
        while (field.evaluate().isEmpty) {
          final remaining = timeout - summaryWait.elapsed;
          if (remaining <= Duration.zero) break;
          await tester.pump(remaining < step ? remaining : step);
        }
      }

      await waitForField(find.text(supervisor['name'] as String));
      expect(find.text(supervisor['name'] as String), findsOneWidget);
      final actor = find.textContaining('Actor #${supervisor['actor_id']}');
      await waitForField(actor);
      expect(actor, findsOneWidget);
      final expectedStatus = switch (supervisor['status']) {
        'healthy' => 'Check-in: Healthy',
        'late' => 'Check-in: Late',
        'absent' => 'Missed check-in',
        _ => fail(
          'Unexpected bound Supervisor status from the disposable seed',
        ),
      };
      await waitForField(find.text(expectedStatus));
      expect(find.text(expectedStatus), findsOneWidget);
      final context = tester.element(find.text(expectedStatus));
      for (final field in ['checked_at', 'next_check_at']) {
        final instant = DateTime.parse(supervisor[field] as String);
        final local = compactLocalTime(context, instant);
        final offset = instant.toLocal().timeZoneOffset;
        final hours = offset.inHours.abs().toString().padLeft(2, '0');
        final minutes = (offset.inMinutes.abs() % 60).toString().padLeft(2, '0');
        final zone = "UTC${offset.isNegative ? '-' : '+'}$hours:$minutes";
        final tooltip = find.byTooltip('$local $zone');
        await waitForField(tooltip);
        expect(tooltip, findsOneWidget);
      }
      final report = find.text(
        supervisor['note'] as String? ?? 'No report provided',
      );
      await waitForField(report);
      expect(report, findsOneWidget);
      final members = find.text('Team members');
      await tester.ensureVisible(members);
      await tester.tap(members);
      await tester.pumpAndSettle(const Duration(milliseconds: 100));
      expect(
        find.text(const String.fromEnvironment('EXPECTED_MEMBER')),
        findsOneWidget,
      );
      await tester.binding.handlePopRoute();
      await tester.pumpAndSettle();
      await tester.binding.handlePopRoute();
      await tester.pumpAndSettle();
      await tester.tap(row(unbound));
      await tester.pumpAndSettle();
      expect(find.text('No Supervisor bound'), findsOneWidget);
      expect(find.text(supervisor['name'] as String), findsNothing);
    },
  );

  testWidgets('campaign list agrees with the disposable controller', (t) async {
    final first =
        jsonDecode(const String.fromEnvironment('EXPECTED_CAMPAIGN'))
            as Map<String, dynamic>?;
    app.main();
    await t.pumpAndSettle();
    final open = find.byKey(const ValueKey('nav-campaigns'));
    await t.ensureVisible(open);
    await t.tap(open);
    await t.pumpAndSettle();
    if (first == null) {
      expect(find.text('No campaigns'), findsOneWidget);
      return;
    }
    final card = find.byKey(ValueKey(first['id'] as int));
    Finder inCard(Finder match) => find.descendant(of: card, matching: match);
    final selector = first['selector'] as String;
    final named = RegExp(r'^(label|milestone):\s*(\S.*)$').firstMatch(selector);
    if (named == null) {
      expect(inCard(find.text(selector)), findsOneWidget);
    } else {
      expect(inCard(find.text(named[2]!.trim())), findsOneWidget);
      expect(inCard(find.text(named[1] == 'label' ? 'Label' : 'Milestone')), findsOneWidget);
    }
    expect(inCard(find.text(first['team'] ?? 'Retired team')), findsOneWidget);
    if (first['source'] == null) {
      expect(inCard(find.textContaining('Counts from a')), findsNothing);
    } else {
      final label = first['source'] == 'live'
          ? 'Counts from a live snapshot'
          : 'Counts from a frozen snapshot';
      expect(inCard(find.textContaining(label)), findsOneWidget);
    }
    if (first['merged'] == null || first['scope'] == null) {
      expect(inCard(find.byType(LinearProgressIndicator)), findsNothing);
      final reason = first['reason'];
      final message = switch (reason) {
        'not_read_yet' =>
          'Progress not read yet. Open this campaign in the web UI to read it.',
        'no_snapshot' => 'No snapshot was recorded for this campaign.',
        'before_recording' => 'This campaign predates progress recording.',
        _ => 'Progress unknown',
      };
      expect(inCard(find.text(message)), findsOneWidget);
    } else {
      expect(
        inCard(find.text('${first['merged']} of ${first['scope']} merged')),
        findsOneWidget,
      );
    }
  });
}
