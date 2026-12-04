import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/main.dart' as app;

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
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
    await tester.pumpAndSettle(const Duration(milliseconds: 100));
    expect(find.text('Work items · ${counts['total']}'), findsOneWidget);
    for (final category in [
      'attention',
      'queued',
      'active',
      'review',
      'split',
      'waiting',
      'finished',
      'unknown',
    ]) {
      final value = find.byKey(ValueKey('count-$category'));
      await tester.ensureVisible(value);
      expect(tester.widget<Text>(value).data, '${counts[category] ?? 0}');
    }
    expect(
      find.textContaining('Last successful read:', skipOffstage: false),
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
    expect(find.textContaining('#${item['issue']}'), findsWidgets);
    expect(find.textContaining(item['owner'] as String), findsWidgets);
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
}
