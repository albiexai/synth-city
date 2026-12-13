import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/overview_status_strip.dart';
import 'package:synth_mobile/relative_time.dart' show compactLocalTime;

import 'factory_fixture.dart';

final class _Transport implements FactoryTransport {
  _Transport(this.response);
  final FactoryResponse response;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async => response;

  @override
  void close() {}
}

final _observed = DateTime.utc(2026, 9, 30, 12);

Future<void> _open(
  WidgetTester tester, {
  Map<String, Object?>? automation,
  bool stale = false,
}) async {
  final wire = fixture('overview', 'normal')..remove('automation');
  if (automation != null) wire['automation'] = automation;
  final client = FactoryClient(transport: _Transport(ok(wire)));
  addTearDown(client.close);
  final observation = await client.overview(Uri.https('disposable.invalid'));
  final now = stale ? _observed.add(const Duration(hours: 2)) : _observed;
  await tester.pumpWidget(MaterialApp(
    home: Scaffold(
      body: ListView(
        children: [
          OverviewStatusStrip(
            observation: observation,
            now: now,
            fresh: !stale,
            lastRead: now,
          ),
          Semantics(container: true, header: true, child: const Text('Needs you')),
        ],
      ),
    ),
  ));
}

void main() {
  for (final stale in [false, true]) {
    testWidgets('TalkBack reaches observation before status (stale: $stale)', (t) async {
      await _open(t, stale: stale);
      final context = t.element(find.byType(OverviewStatusStrip));
      final observedLabel =
          'Observed ${stale ? '2 h ago' : 'just now'}. Observation time: ${compactLocalTime(context, _observed)} (local)';
      final labels = t.semantics.simulatedAccessibilityTraversal()
          .map((node) => node.getSemanticsData().label);
      expect(labels, containsAllInOrder([
        observedLabel,
        stale ? 'Stale' : 'Live',
        if (stale)
          'Read just now. Last successful read: ${compactLocalTime(context, _observed.add(const Duration(hours: 2)))} (local)',
        'Scheduler unknown · Mode unknown',
        'Repository intake: eligibility unknown · configured count unknown',
        'Needs you',
      ]));
    });
  }

  testWidgets('a running scheduler does not imply eligible repositories', (t) async {
    await _open(t, automation: {
      'runtime': {'scheduler_state': 'running', 'mode': 'normal'},
      'configured_scopes': 3,
      'intake_eligible_scopes': 0,
    });
    expect(find.text('Scheduler running'), findsOneWidget);
    expect(find.text('Repository intake: 0 eligible · 3 configured'), findsOneWidget);
    final context = t.element(find.byType(OverviewStatusStrip));
    final stamp = 'Observation time: ${compactLocalTime(context, _observed)} (local)';
    expect(find.semantics.byLabel('Observed just now. $stamp'), findsOne);
    expect(find.textContaining('Read just now'), findsNothing);
    await t.longPress(find.text('Observed just now'));
    await t.pump(const Duration(milliseconds: 200));
    expect(find.text(stamp), findsOneWidget);
  });

  testWidgets('recovery-only and stopped scheduler are distinct observations', (t) async {
    await _open(t, automation: {
      'runtime': {'scheduler_state': 'stopped', 'mode': 'recovery_only'},
      'configured_scopes': 4,
    });
    expect(find.text('Scheduler stopped · Recovery only'), findsOneWidget);
    expect(find.text('Repository intake: eligibility unknown · 4 configured'), findsOneWidget);
  });

  testWidgets('old controller with a fresh phone read shows both local times', (t) async {
    await _open(t, stale: true);
    expect(find.text('Scheduler unknown · Mode unknown'), findsOneWidget);
    expect(find.text('Repository intake: eligibility unknown · configured count unknown'), findsOneWidget);
    final read = _observed.add(const Duration(hours: 2));
    final context = t.element(find.byType(OverviewStatusStrip));
    for (final (label, stamp) in [
      ('Observed 2 h ago', 'Observation time: ${compactLocalTime(context, _observed)} (local)'),
      ('Read just now', 'Last successful read: ${compactLocalTime(context, read)} (local)'),
    ]) {
      expect(find.semantics.byLabel('$label. $stamp'), findsOne);
      expect(find.byTooltip(stamp), findsOneWidget);
    }
  });
}
