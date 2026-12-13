import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

import 'factory_fixture.dart';
import 'overflow_actions.dart';
import 'overview_campaign_fixture.dart';
import 'recent_history_fixture.dart';

class _Transport implements FactoryTransport {
  final names = <String, Future<FactoryResponse>>{};
  final rejected = <String>{};
  final offline = <String>{};
  final visits = <Uri>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    visits.add(uri);
    expect(session, isNull);
    if (offline.contains(uri.host)) throw const SocketException('offline');
    return switch (uri.path) {
      '/api/v1/status' =>
        await (names[uri.host] ?? Future.value(_name(uri.host))),
      '/api/v1/factory/overview' =>
        rejected.contains(uri.host)
            ? FactoryResponse(401, [])
            : ok(fixture('overview', 'normal')),
      campaignListPath => liveCampaignPage(const []),
      _ => throw StateError('Unexpected read: ${uri.path}'),
    };
  }

  @override
  void close() {}
}

FactoryResponse _name(String label) => ok({
  'instance': {'name_configured': true, 'name': label},
});

Future<void> _select(WidgetTester t, String origin) async {
  await chooseOverflow(t, 'Change controller');
  await t.enterText(find.byType(TextField), origin);
  await t.tap(find.text('Connect'));
  await t.pumpAndSettle();
}

void main() {
  const channel = MethodChannel('synth_mobile/recent_controllers');
  final messenger =
      TestWidgetsFlutterBinding.ensureInitialized().defaultBinaryMessenger;
  late String disk;
  late _Transport wire;
  setUp(() {
    mockShortcutSessions();
    disk = '[]';
    wire = _Transport();
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'read') return disk;
      if (call.method != 'write') throw StateError('Unexpected storage method');
      disk = call.arguments as String;
      return null;
    });
  });
  tearDown(() => messenger.setMockMethodCallHandler(channel, null));

  Future<void> start(WidgetTester t) async {
    await t.pumpWidget(SynthMobile(client: FactoryClient(transport: wire)));
    await t.pumpAndSettle();
  }

  const first = 'https://workshop.invalid:8443';
  const second = 'https://workshop.invalid:9443';
  const loopback = 'http://127.0.0.1:18765';
  final saved = jsonEncode([
    {'origin': 'http://insecure.invalid'},
    {'origin': first, 'name': 'Outdated alias'},
    {'origin': second},
  ]);

  void expectOnlyOrigin(String origin) {
    expect(wire.visits.map((uri) => uri.origin).toSet(), {origin});
    expect(
      wire.visits.map((uri) => uri.path),
      containsAll(['/api/v1/status', '/api/v1/factory/overview']),
    );
  }

  testWidgets('cold launch waits for history before any controller read', (
    t,
  ) async {
    final history = Completer<String>();
    final identity = Completer<FactoryResponse>();
    wire.names[Uri.parse(first).host] = identity.future;
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'read') return history.future;
      if (call.method == 'write') return null;
      throw StateError('Unexpected storage method');
    });
    await t.pumpWidget(SynthMobile(client: FactoryClient(transport: wire)));
    await t.pump(const Duration(seconds: 1));
    expect(wire.visits, isEmpty);

    history.complete(saved);
    await t.pumpAndSettle();
    expectOnlyOrigin(first);
    expect(find.textContaining('Outdated alias'), findsNothing);
    identity.complete(_name('Live workshop'));
    await t.pumpAndSettle();
    expect(find.text('Live workshop'), findsWidgets);
    expectOnlyOrigin(first);
  });

  for (final (scenario, snapshot) in [
    ('fresh', null),
    ('corrupt', '[broken'),
    ('unreadable', PlatformException(code: 'storage_unavailable')),
    ('invalid-only', '[{"origin":"http://insecure.invalid"}]'),
  ]) {
    testWidgets('$scenario history opens only the original loopback', (
      t,
    ) async {
      messenger.setMockMethodCallHandler(channel, (call) async {
        expect(call.method, 'read');
        if (snapshot is PlatformException) throw snapshot;
        return snapshot;
      });
      await start(t);
      expectOnlyOrigin(loopback);
    });
  }

  for (final denied in [false, true]) {
    final failure = denied ? '401' : 'offline';
    testWidgets('restored $failure controller does not fail over', (t) async {
      disk = saved;
      (denied ? wire.rejected : wire.offline).add(Uri.parse(first).host);
      await start(t);
      expect(
        find.text(denied ? 'Sign-in required' : 'Overview unavailable'),
        findsOneWidget,
      );
      expect(find.textContaining('Outdated alias'), findsNothing);
      expectOnlyOrigin(first);
      if (denied) {
        expect((jsonDecode(disk) as List).map((e) => e['origin']), [second]);
      }
    });
  }

  testWidgets('cold restart skips the controller forgotten in the picker', (
    t,
  ) async {
    disk = saved;
    await start(t);
    expectOnlyOrigin(first);
    await chooseOverflow(t, 'Change controller');
    final forget = find.byTooltip('Forget $first');
    await t.ensureVisible(forget);
    await t.tap(forget);
    await t.pumpAndSettle();
    await t.tap(find.text('Cancel'));
    await t.pumpAndSettle();
    expectOnlyOrigin(first);

    await t.pumpWidget(const SizedBox.shrink());
    wire = _Transport();
    await start(t);
    expectOnlyOrigin(second);
  });

  testWidgets('a late identity can only label its own successful selection', (
    t,
  ) async {
    const first = 'https://one.invalid';
    const second = 'https://two.invalid:8443';
    final lateName = Completer<FactoryResponse>();
    wire.names['one.invalid'] = lateName.future;
    wire.names['two.invalid'] = Future.value(_name('North workshop'));
    await start(t);
    expect(jsonDecode(disk), isEmpty); // No shortcut for the implicit default.
    await _select(t, first);
    await _select(t, second);
    lateName.complete(_name('Stale name'));
    await t.pumpAndSettle();
    final entries = jsonDecode(disk) as List;
    expect(entries.map((e) => e['origin']), [second, first]);
    expect(entries.first['name'], 'North workshop');
    expect(disk, isNot(contains('Stale name')));
    expect(
      wire.visits.where((u) => u.host == 'two.invalid').map((u) => u.path),
      unorderedEquals([
        '/api/v1/status',
        '/api/v1/factory/overview',
        campaignListPath,
      ]),
    );
  });

  testWidgets(
    'late name upgrades host fallback; 401 removes only its own shortcut',
    (t) async {
      const denied = 'https://old.invalid';
      const other = 'https://other.invalid';
      final lateName = Completer<FactoryResponse>();
      wire.names['old.invalid'] = lateName.future;
      await start(t);
      await _select(t, other);
      await _select(t, denied);
      expect((jsonDecode(disk) as List).first['origin'], denied);
      lateName.complete(_name('Old workshop'));
      await t.pumpAndSettle();
      expect((jsonDecode(disk) as List).first['name'], 'Old workshop');
      wire.rejected.add('old.invalid');
      await refreshVisible(t);
      expect(find.text('Sign-in required'), findsOneWidget);
      expect((jsonDecode(disk) as List).map((e) => e['origin']), [other]);
      expect(disk, isNot(contains('Old workshop')));
    },
  );

  testWidgets(
    'a public name alone cannot create a shortcut for a denied factory',
    (t) async {
      wire.rejected.add('denied.invalid');
      wire.names['denied.invalid'] = Future.value(_name('Private label'));
      await start(t);
      await _select(t, 'https://denied.invalid');
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(jsonDecode(disk), isEmpty);
    },
  );
}
