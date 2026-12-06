import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

import 'factory_fixture.dart';
import 'overflow_actions.dart';
import 'overview_campaign_fixture.dart';

class _Transport implements FactoryTransport {
  final names = <String, Future<FactoryResponse>>{};
  final rejected = <String>{};
  final visits = <Uri>[];

  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) async {
    visits.add(uri);
    expect(authorization, isNull);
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
