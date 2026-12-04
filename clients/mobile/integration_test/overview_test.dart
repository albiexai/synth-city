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
}
