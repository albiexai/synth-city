import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/main.dart' as app;

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  testWidgets('active campaign agrees across Overview, team detail and Work', (
    tester,
  ) async {
    // Only the guarded host runner supplies these public projections. Use the
    // real app transport over adb reverse; no injected controller or handler.
    const raw = String.fromEnvironment('EXPECTED_CAMPAIGN_JOURNEY');
    expect(raw, isNotEmpty, reason: 'Run tool/test_disposable_campaign.sh');
    final expected = jsonDecode(raw) as Map<String, dynamic>;
    final headline = find.text(
      '${expected['done']} of ${expected['scope']} done',
    );
    final closed = find.text('${expected['closed']} closed without delivery');
    final scopeCount = find.text('${expected['scope']} issues in scope');
    final campaignName = (expected['selector'] as String).substring('milestone:'.length);
    Finder keyed(String id) => find.byKey(ValueKey(id));

    Future<void> waitFor(Finder finder) async {
      for (var i = 0; i < 100 && finder.evaluate().isEmpty; i++) {
        await tester.pump(const Duration(milliseconds: 100));
      }
      expect(finder, findsOneWidget);
    }

    Future<void> tap(Finder finder) async {
      await waitFor(finder);
      await tester.ensureVisible(finder);
      await tester.pumpAndSettle();
      await tester.tap(finder);
      await tester.pumpAndSettle();
    }

    Future<void> checkHeadline() async {
      await waitFor(headline);
      await tester.ensureVisible(closed);
      expect(closed, findsOneWidget);
      expect(find.text('scope unknown'), findsNothing);
    }

    app.main();
    await checkHeadline();
    final reminder = find.text('Workspace release overdue · #${expected['reminderIssue']}');
    await tap(reminder);
    await waitFor(find.text(expected['reminderTitle'] as String));
    expect(find.text('Work item'), findsOneWidget);
    await tester.binding.handlePopRoute();
    await tester.pumpAndSettle();
    await waitFor(reminder);
    await tap(keyed('nav-teams'));
    await tap(keyed('team-${expected['team']}'));
    await checkHeadline();

    await tap(keyed('nav-work'));
    final scope = keyed('work-scope');
    Finder selected(String label) =>
        find.descendant(of: scope, matching: find.text(label));
    await waitFor(selected('This campaign'));
    await waitFor(scopeCount);
    await waitFor(find.text(campaignName));
    expect(find.text('Milestone'), findsOneWidget);
    await waitFor(keyed('work-item-${expected['mergedItem']}'));
    final outside = keyed('work-item-${expected['outsideItem']}');
    expect(outside, findsNothing);

    await tap(scope);
    await tap(keyed('work-scope-all'));
    await waitFor(find.text('${expected['allTime']} items, all time'));
    expect(selected('All time'), findsOneWidget);
    final list = keyed('work-list');
    final scroll = find.descendant(of: list, matching: find.byType(Scrollable));
    await tester.scrollUntilVisible(
      outside,
      200,
      scrollable: scroll,
    );
    expect(outside, findsOneWidget);

    // A previous team filter and campaign preference must not narrow a
    // factory-wide count. Verify actual row identities, not just the label.
    await tester.scrollUntilVisible(keyed('work-team'), -200, scrollable: scroll);
    await tap(keyed('work-team'));
    await tap(keyed('team-${expected['team']}'));
    await tap(keyed('nav-overview'));
    final attention = expected['attentionItems'] as List;
    expect(tester.widget<Text>(keyed('count-attention')).data, '${attention.length}');
    await tap(keyed('tile-attention'));
    final noun = attention.length == 1 ? 'item' : 'items';
    await waitFor(find.text('${attention.length} $noun, all time'));
    expect(find.text('All teams'), findsOneWidget);
    for (final id in attention) {
      await waitFor(keyed('work-item-$id'));
    }

    // Open this exact campaign from the dashboard, not the last Work filter.
    await tap(keyed('nav-overview'));
    await tap(headline);
    await waitFor(scopeCount);
    await waitFor(find.text(campaignName));
    for (final id in expected['campaignItems'] as List) {
      await tester.scrollUntilVisible(
        keyed('work-item-$id'), 150,
        scrollable: scroll,
      );
      expect(keyed('work-item-$id'), findsOneWidget);
    }
    for (final id in attention) {
      expect(keyed('work-item-$id'), findsNothing);
    }

    await tap(keyed('nav-overview'));
    final total = keyed('tile-total');
    final campaignTotal = (expected['campaignItems'] as List).length;
    await tester.scrollUntilVisible(total, 150);
    await waitFor(find.text('View all $campaignTotal'));
    // The fixture has one active item outside the campaign.
    final active = keyed('count-active');
    expect(tester.widget<Text>(active).data, '0');
    await tap(find.text('All time'));
    await waitFor(find.text('View all ${expected['allTime']}'));
    expect(tester.widget<Text>(active).data, '1');
    await tap(find.text('This campaign'));
    await waitFor(find.text('Work · $campaignName'));
    await waitFor(find.text('View all $campaignTotal'));
    await tap(total);
    await waitFor(selected('This campaign'));
    await waitFor(keyed('work-item-${expected['mergedItem']}'));
    expect(outside, findsNothing);
  });
}
