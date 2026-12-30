import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/brand.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

import 'factory_fixture.dart';
import 'overflow_actions.dart';
import 'recent_history_fixture.dart';
import 'overview_campaign_fixture.dart';
import 'version_line.dart';

const _origin = 'http://127.0.0.1:18765';

class _Transport implements FactoryTransport {
  _Transport(this.status, this.health);
  final Future<FactoryResponse> status;
  final Future<FactoryResponse>? health;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async =>
      switch (uri.path) {
        '/health' => await health ?? ok({'status': 'running'}),
        '/api/v1/status' => await status,
        '/api/v1/factory/overview' => ok(fixture('overview', 'normal')),
        campaignListPath => liveCampaignPage(const []),
        _ => throw StateError('Unexpected read: $uri'),
      };

  @override
  void close() {}
}

FactoryResponse _instance(String name, {required bool configured}) => ok({
  'instance': {
    'name': name,
    'name_configured': configured,
    'hostname': 'assembly-01.example.org',
    'short_hostname': 'assembly-01',
  },
});

Future<void> _open(
  WidgetTester tester,
  Future<FactoryResponse> status, {
  double scale = 1,
  Future<FactoryResponse>? health,
}) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = const Size(360, 800);
  tester.platformDispatcher.textScaleFactorTestValue = scale;
  addTearDown(tester.view.reset);
  addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
  await tester.pumpWidget(
    SynthMobile(
      client: FactoryClient(
        transport: _Transport(status, health),
        now: tester.binding.clock.now,
      ),
    ),
  );
  await tester.pumpAndSettle();
}

Finder _in(Finder root, Finder matching) =>
    find.descendant(of: root, matching: matching);

void _expectIdentity(WidgetTester tester, Finder root, String? name) {
  final url = _in(root, find.text(_origin));
  expect(url, findsOneWidget);
  final lines = tester.widgetList<Text>(
    find.descendant(
      of: _in(root, find.byType(FactoryIdentity)),
      matching: find.byType(Text),
    ),
  );
  expect(lines.map((line) => line.data), [if (name != null) name, _origin]);
  if (name != null) {
    expect(
      tester.getBottomLeft(_in(root, find.text(name))).dy,
      lessThanOrEqualTo(tester.getTopLeft(url).dy),
    );
    expect(
      lines.first.style!.fontSize!,
      greaterThan(lines.last.style!.fontSize!),
    );
  }
}

void main() {
  setUp(mockRecentControllerHistory);
  final toolbar = find.byType(AppBar);
  final about = find.byType(AboutScreen);
  for (final (label, response, name) in [
    ('configured', _instance('Night shift', configured: true), 'Night shift'),
    ('hostname', _instance('Unused', configured: false), 'assembly-01'),
    ('missing', ok({}), null),
    ('failed', const FactoryResponse(503, []), null),
  ]) {
    testWidgets('$label identity in Overview and About', (tester) async {
      await _open(tester, Future.value(response));
      expect(find.byKey(const ValueKey('tile-attention')), findsOneWidget);
      _expectIdentity(tester, toolbar, name);
      expect(
        tester.getTopRight(_in(toolbar, find.byType(SquareMark))).dx,
        lessThan(tester.getTopLeft(_in(toolbar, find.text(_origin))).dx),
      );
      await chooseOverflow(tester, 'About');
      await tester.pumpAndSettle();
      _expectIdentity(tester, about, name);
    });
  }

  testWidgets('an advisory leaves valid counts and updates open About', (t) async {
    final pending = Completer<FactoryResponse>();
    await _open(t, Future.value(ok({})), health: pending.future);
    final attention = find.byKey(const ValueKey('tile-attention'));
    expect(attention, findsOneWidget);
    await chooseOverflow(t, 'About');
    await t.pumpAndSettle();
    expect(find.text('Controller version Unknown'), findsOneWidget);
    pending.complete(ok({'version': tooNewVersion}));
    await t.pumpAndSettle();
    expect(find.text('Controller version $tooNewVersion'), findsOneWidget);
    await t.binding.handlePopRoute();
    await t.pumpAndSettle();
    expect(find.textContaining('Update the app.'), findsOneWidget);
    expect(attention, findsOneWidget);
  });

  testWidgets('late long name updates open About and stays audible at 200%', (
    tester,
  ) async {
    const name = 'Assembly line for overnight builds in the northern district';
    final pending = Completer<FactoryResponse>();
    await _open(tester, pending.future, scale: 2);
    _expectIdentity(tester, toolbar, null);
    expect(find.byKey(const ValueKey('tile-attention')), findsOneWidget);
    await chooseOverflow(tester, 'About');
    await tester.pumpAndSettle();
    _expectIdentity(tester, about, null);
    pending.complete(_instance(name, configured: true));
    await tester.pumpAndSettle();
    await tester.ensureVisible(_in(about, find.text(name)));
    await tester.pumpAndSettle();
    void expectLongName(Finder root, {required bool inToolbar}) {
      _expectIdentity(tester, root, name);
      final label = _in(root, find.text(name));
      final title = tester.widget<Text>(label);
      expect(title.maxLines, inToolbar ? 1 : isNull);
      if (inToolbar) expect(title.overflow, TextOverflow.ellipsis);
      expect(tester.getSemantics(label).label, contains(name));
      expect(tester.takeException(), isNull);
    }

    expectLongName(about, inToolbar: false);
    await tester.binding.handlePopRoute();
    await tester.pumpAndSettle();
    expectLongName(toolbar, inToolbar: true);
  });
}
