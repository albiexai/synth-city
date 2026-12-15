import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factories_screen.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/recent_controllers.dart';

import 'factory_fixture.dart';
import 'golden_fonts.dart';

const _a = 'https://atlas.example.invalid';
const _b = 'https://atlas.example.invalid:8443';
const _c = 'https://lab.example.invalid';
const _overview = '/api/v1/factory/overview';
const _frame = ValueKey('factories-proof');

class _Wire implements FactoryTransport {
  final log = <String>[];
  final signed = <String>{_a};
  final opened = <Uri>[];
  late String disk;
  bool failRead = false;
  bool failWrite = false;
  int busy = 0;
  FutureOr<FactoryResponse?> Function(Uri)? intercept;

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    final health = uri.path == '/health';
    final remove = uri.path == AuthPost.signOut.path;
    expect(health || remove || uri.path == _overview, isTrue);
    expect(post != null, remove);
    expect(session == (health ? null : 'synthetic-${uri.port}'), isTrue);
    if (!health) expect(signed.contains(uri.origin), isTrue);
    expect(busy, 0, reason: 'One factory request at a time');
    busy++;
    try {
      log.add('$uri');
      final replacement = await intercept?.call(uri);
      if (replacement != null) return replacement;
      if (uri.origin == _c) throw const SocketException('off network');
      if (remove) return const FactoryResponse(204, []);
      if (health) return ok({'status': 'running', 'name': 'Untrusted name'});
      return ok({
        'schema_version': 1,
        'counts': {'attention': uri.origin == _a ? 3 : 0, 'review': 1},
      });
    } finally {
      busy--;
    }
  }

  @override
  void close() {}
}

Future<void> _open(
  WidgetTester t,
  _Wire wire, {
  List<String> origins = const [_a, _b],
  Brightness brightness = Brightness.light,
}) async {
  const storage = MethodChannel('synth_mobile/recent_controllers');
  const sessions = MethodChannel('synth_mobile/sessions');
  final channel = t.binding.defaultBinaryMessenger;
  wire.disk = jsonEncode([
    for (final address in origins)
      {
        'origin': address,
        'name': address == _c ? 'Private lab' : 'Atlas Factory',
        'sign_in_state': 'signed_in', // Stale flags never grant access.
        'last_seen_at': t.binding.clock
            .now()
            .toUtc()
            .subtract(const Duration(hours: 2))
            .toIso8601String(),
      },
  ]);
  channel.setMockMethodCallHandler(storage, (call) async {
    if (call.method == 'read' ? wire.failRead : wire.failWrite) {
      throw PlatformException(code: 'storage_unavailable');
    }
    if (call.method == 'read') return wire.disk;
    wire.disk = call.arguments as String;
    return null;
  });
  channel.setMockMethodCallHandler(sessions, (call) async {
    final key = call.arguments['origin'] as String;
    if (call.method == 'read')
      return wire.signed.contains(key)
          ? 'synthetic-${Uri.parse(key).port}'
          : null;
    if (call.method == 'delete') {
      wire.signed.remove(key);
      return null;
    }
    throw StateError('Unexpected vault write');
  });
  addTearDown(() {
    channel.setMockMethodCallHandler(storage, null);
    channel.setMockMethodCallHandler(sessions, null);
  });
  final client = FactoryClient(
    transport: wire,
    now: t.binding.clock.now,
    credentialSource: (_) =>
        throw StateError('Must never consult the active tab'),
  );
  final recents = RecentControllers(client: client);
  addTearDown(client.close);
  addTearDown(recents.dispose);
  await recents.load();
  await t.pumpWidget(
    RepaintBoundary(
      key: _frame,
      child: MaterialApp(
        theme: blueHourTheme(brightness),
        debugShowCheckedModeBanner: false,
        home: FactoriesScreen(
          client: client,
          recents: recents,
          onOpen: wire.opened.add,
        ),
      ),
    ),
  );
  await t.pumpAndSettle();
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUpAll(loadSdkFonts);

  testWidgets(
    'one private read per signed-in origin; no name or counts from cached flags',
    (t) async {
      final wire = _Wire();
      await _open(t, wire, origins: [_a, _b, _c]);
      expect(wire.log, [
        '$_a/health',
        '$_a$_overview',
        '$_b/health',
        '$_c/health',
      ]);
      expect(find.text('Atlas Factory'), findsOneWidget);
      expect(find.text('Private lab'), findsNothing);
      expect(find.text('Untrusted name'), findsNothing);
      expect(find.text('Needs you 3'), findsOneWidget);
      expect(find.text('In review 1'), findsOneWidget);
      expect(find.text('Sign in needed'), findsOneWidget);
      expect(find.text('Not reachable from this network'), findsOneWidget);
      expect(wire.disk, isNot(contains('attention')));
      await t.ensureVisible(find.text(_b));
      await t.tap(find.text(_b));
      expect(wire.opened, [Uri.parse(_b)]);
    },
  );

  testWidgets('Retry checks storage after a failed write even when offline', (
    t,
  ) async {
    final wire = _Wire()..failWrite = true;
    await _open(t, wire, origins: [_a]);
    final banner = find.text('Local storage unavailable');
    expect(banner, findsOneWidget);
    final committed = wire.disk;

    // No successful row refresh can mask a no-op Retry with a later write.
    wire.intercept = (_) => throw const SocketException('offline');
    wire.failRead = true;
    await t.tap(find.text('Retry'));
    await t.pumpAndSettle();
    expect(banner, findsOneWidget);
    expect(find.text(_a), findsOneWidget);

    wire.failRead = false;
    wire.failWrite = false;
    await t.tap(find.text('Retry'));
    await t.pumpAndSettle();
    expect(banner, findsNothing);
    expect(find.text('Retry'), findsNothing);
    expect(find.text('Not reachable from this network'), findsOneWidget);
    expect(wire.disk, committed);

    wire.intercept = null;
    await t.tap(find.byTooltip('Refresh factories'));
    await t.pumpAndSettle();
    expect(find.text('Signed in'), findsOneWidget);
    expect(wire.disk, isNot(committed));
    expect(banner, findsNothing);
  });

  testWidgets(
    'request serialization includes delayed reads, refresh joins in flight, 401 clears just one row',
    (t) async {
      final wire = _Wire()..signed.add(_b);
      final pending = Completer<FactoryResponse>();
      wire.intercept = (uri) =>
          '$uri' == '$_a$_overview' ? pending.future : null;
      await _open(t, wire);
      await t.tap(find.byTooltip('Refresh factories'));
      await t.pump(const Duration(seconds: 35));
      expect(wire.log, ['$_a/health', '$_a$_overview']);
      pending.complete(const FactoryResponse(401, []));
      await t.pumpAndSettle();
      expect(wire.log, [
        '$_a/health',
        '$_a$_overview',
        '$_b/health',
        '$_b$_overview',
      ]);
      expect(wire.signed, {_b});
      expect(find.text('Sign in needed'), findsOneWidget);
      expect(find.text('Signed in'), findsOneWidget);
      expect(find.text('Needs you 0'), findsOneWidget);
      expect(find.text('Atlas Factory'), findsOneWidget);
      expect(
        (jsonDecode(wire.disk) as List).first['sign_in_state'],
        'signed_out',
      );
      wire.log.clear();
      await t.pump(const Duration(seconds: 31));
      await t.pumpAndSettle();
      expect(wire.log, ['$_a/health', '$_b/health', '$_b$_overview']);
    },
  );

  testWidgets(
    'a 429 blocks manual and automatic reads only for its own factory',
    (t) async {
      final wire = _Wire();
      wire.intercept = (uri) => '$uri' == '$_a$_overview'
          ? const FactoryResponse(429, [], retryAfter: '50')
          : null;
      await _open(t, wire);
      expect(find.text('Rate limited'), findsOneWidget);
      wire.intercept = null;
      wire.log.clear();
      await t.tap(find.byTooltip('Refresh factories'));
      await t.pumpAndSettle();
      await t.pump(const Duration(seconds: 31));
      await t.pumpAndSettle();
      expect(wire.log, ['$_b/health', '$_b/health']);
      await t.pump(const Duration(seconds: 20));
      await t.pumpAndSettle();
      expect(wire.log.last, '$_a$_overview');
      expect(find.text('Signed in'), findsOneWidget);
    },
  );

  testWidgets(
    'pause mid-health prevents private and queued reads; catch up once on resume',
    (t) async {
      final first = Completer<FactoryResponse>();
      final wire = _Wire()..intercept = (_) => first.future;
      await _open(t, wire);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      wire.intercept = null;
      first.complete(ok({'status': 'running'}));
      await t.pump(const Duration(minutes: 4));
      expect(wire.log, ['$_a/health']);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await t.pumpAndSettle();
      expect(wire.log, [
        '$_a/health',
        '$_a/health',
        '$_a$_overview',
        '$_b/health',
      ]);
    },
  );

  testWidgets(
    'a covered list pauses; cancel leaves both rows, confirmation signs out only that address',
    (t) async {
      final wire = _Wire()..signed.add(_b);
      await _open(t, wire);
      expect(find.text('Atlas Factory'), findsNWidgets(2));
      wire.log.clear();
      await t.tap(find.byTooltip('Remove $_a'));
      await t.pumpAndSettle();
      await t.pump(const Duration(minutes: 2));
      expect(wire.log, isEmpty);
      await t.tap(find.text('Cancel'));
      await t.pumpAndSettle();
      expect(wire.signed, {_a, _b});
      // Either row can resume first. Each must refresh exactly once in order.
      expect(wire.log, hasLength(4));
      for (final origin in [_a, _b]) {
        expect(find.text(origin), findsOneWidget);
        expect(wire.log.where((url) => Uri.parse(url).origin == origin), [
          '$origin/health',
          '$origin$_overview',
        ]);
      }
      wire.log.clear();
      await t.tap(find.byTooltip('Remove $_a'));
      await t.pumpAndSettle();
      await t.tap(find.text('Remove'));
      await t.pumpAndSettle();
      expect(wire.log.where((url) => url.endsWith(AuthPost.signOut.path)), [
        '$_a${AuthPost.signOut.path}',
      ]);
      expect(wire.signed, {_b});
      expect(find.text(_a), findsNothing);
      expect(find.text(_b), findsOneWidget);
    },
  );

  testWidgets(
    'malformed counts or 403 cannot leak prior data or imply sign-out',
    (t) async {
      final wire = _Wire()..signed.add(_b);
      await _open(t, wire);
      wire.intercept = (uri) => uri.path != _overview
          ? null
          : uri.origin == _a
          ? ok({
              'schema_version': 1,
              'counts': {'review': 0},
            })
          : const FactoryResponse(403, []);
      await t.tap(find.byTooltip('Refresh factories'));
      await t.pumpAndSettle();
      expect(find.text('Counts unavailable'), findsOneWidget);
      expect(find.text('Not allowed'), findsOneWidget);
      expect(find.text('Atlas Factory'), findsNothing);
      expect(find.textContaining('Needs you'), findsNothing);
      expect(wire.signed, {_a, _b});
    },
  );

  testWidgets(
    'address validation and last entry stay reachable with large text and keyboard',
    (t) async {
      t.view.devicePixelRatio = 1;
      t.view.physicalSize = const Size(390, 844);
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      addTearDown(t.view.reset);
      final wire = _Wire();
      final origins = [
        for (var i = 1; i <= 8; i++) 'https://station$i.invalid',
      ];
      await _open(t, wire, origins: origins);
      await t.ensureVisible(find.text(origins.last));
      await t.tap(find.text(origins.last));
      expect(wire.opened, [Uri.parse(origins.last)]);
      await t.tap(find.byTooltip('Add factory'));
      await t.pumpAndSettle();
      t.view.viewInsets = const FakeViewPadding(bottom: 320);
      await t.pumpAndSettle();
      for (final address in ['$_a/private', 'http://example.invalid', _b]) {
        await t.enterText(find.byType(TextField), address);
        await t.pumpAndSettle();
        await t.ensureVisible(find.text('Connect'));
        await t.tap(find.text('Connect'));
        await t.pumpAndSettle();
        if (address != _b) expect(find.byType(TextField), findsOneWidget);
      }
      expect(wire.opened, [Uri.parse(origins.last), Uri.parse(_b)]);
      expect(wire.log, [for (final origin in origins) '$origin/health']);
    },
  );

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets(
        'Factories at 390dp ${mode.name} text $scale',
        (t) async {
          t.view.devicePixelRatio = 1;
          t.view.physicalSize = const Size(390, 844);
          t.platformDispatcher.textScaleFactorTestValue = scale;
          addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
          addTearDown(t.view.reset);
          await _open(t, _Wire(), origins: [_a, _b, _c], brightness: mode);
          final suffix = scale == 1 ? '' : '_200pct';
          await expectLater(
            find.byKey(_frame),
            matchesGoldenFile('goldens/factories_${mode.name}$suffix.png'),
          );
        },
        variant: TargetPlatformVariant.only(TargetPlatform.android),
      );
    }
  }
}
