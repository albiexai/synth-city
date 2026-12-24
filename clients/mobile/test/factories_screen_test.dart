import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factories_screen.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/factory_pairing.dart';
import 'package:synth_mobile/read_components.dart';
import 'package:synth_mobile/recent_controllers.dart';

import 'factory_fixture.dart';
import 'golden_fonts.dart';

const _a = 'https://atlas.example.invalid';
const _b = 'https://atlas.example.invalid:8443';
const _c = 'https://lab.example.invalid';
const _overview = '/api/v1/factory/overview';
const _status = '/api/v1/auth/status';
const _id = '6033ba6a-cc31-4153-bfff-7dd22a7802ee';
const _other = 'c22f4218-4ed1-4284-8aa7-84c91bfa19d2';

FactoryResponse _reply({
  String id = _other,
  bool enabled = true,
  bool phone = true,
}) => ok({
  'instance_id': id,
  'signin_enabled': enabled,
  'device_flow_enabled': phone,
});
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
    final public = health || uri.path == _status;
    final remove = uri.path == AuthPost.signOut.path;
    expect(public || remove || uri.path == _overview, isTrue);
    expect(post != null, remove);
    expect(session == (public ? null : 'synthetic-${uri.port}'), isTrue);
    if (!public) expect(signed.contains(uri.origin), isTrue);
    expect(busy, 0, reason: 'One factory request at a time');
    busy++;
    try {
      log.add('$uri');
      final replacement = await intercept?.call(uri);
      if (replacement != null) return replacement;
      if (uri.path == _status) return _reply();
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
        if (address == _a) 'instance_id': _id,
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

Future<void> _tap(WidgetTester t, String label) async {
  final target = find.text(label);
  await t.ensureVisible(target);
  await t.pumpAndSettle();
  await t.tap(target);
  await t.pumpAndSettle();
}

Future<void> _add(WidgetTester t) async {
  await t.tap(find.byTooltip('Add factory'));
  await t.pumpAndSettle();
}

Future<void> _check(WidgetTester t, String address) async {
  await t.enterText(find.byType(TextField), address);
  await _tap(t, 'Check address');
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
      expect(find.text('Needs attention 3'), findsOneWidget);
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
      expect(find.text('Needs attention 0'), findsOneWidget);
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

  testWidgets('no count chips while the factory is being removed', (t) async {
    final wire = _Wire();
    await _open(t, wire);
    final signOut = Completer<FactoryResponse>();
    wire.intercept = (uri) =>
        uri.path == AuthPost.signOut.path ? signOut.future : null;
    final row = find.byKey(ValueKey('factory-${Uri.parse(_a)}'));
    Finder chip(String text) =>
        find.descendant(of: row, matching: find.textContaining(text));
    expect(chip('Needs attention'), findsOneWidget);
    await t.tap(find.byTooltip('Remove $_a'));
    await t.pumpAndSettle();
    await t.tap(find.text('Remove'));
    await t.pumpAndSettle();
    expect(chip('Removing'), findsOneWidget);
    expect(chip('Needs attention'), findsNothing);
    expect(chip('In review'), findsNothing);
    signOut.complete(const FactoryResponse(204, []));
    await t.pumpAndSettle();
    expect(row, findsNothing);
  });

  testWidgets('both count chips fit a 320 pixel phone at 200% text', (t) async {
    t.view.devicePixelRatio = 1;
    t.view.physicalSize = const Size(320, 640);
    t.platformDispatcher.textScaleFactorTestValue = 2;
    addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
    addTearDown(t.view.reset);
    await _open(t, _Wire(), origins: [_a]);
    Rect chip(String label) => t.getRect(
      find.ancestor(of: find.text(label), matching: find.byType(StatusChip)),
    );
    final attention = chip('Needs attention 3');
    final review = chip('In review 1');
    for (final rect in [attention, review]) {
      expect(rect.left, greaterThanOrEqualTo(0));
      expect(rect.right, lessThanOrEqualTo(320));
    }
    expect(review.top, greaterThanOrEqualTo(attention.bottom));
    expect(t.takeException(), isNull);
  });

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
      expect(find.textContaining('Needs attention'), findsNothing);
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
        await _tap(t, 'Check address');
        if (address != _b) expect(find.byType(TextField), findsOneWidget);
      }
      expect(wire.log, [
        for (final origin in origins) '$origin/health',
        '$_b$_status',
      ]);
      expect(wire.opened, [Uri.parse(origins.last)]);
      await _tap(t, 'Add');
      expect(wire.opened, [Uri.parse(origins.last), Uri.parse(_b)]);
      expect(jsonDecode(wire.disk), hasLength(8));
      expect(wire.disk, isNot(contains(origins.last)));
    },
  );

  testWidgets(
    'a QR scan checks only public status and needs explicit confirmation',
    (t) async {
      final wire = _Wire();
      await _open(t, wire, origins: []);
      final messenger = t.binding.defaultBinaryMessenger;
      var id = _id;
      messenger.setMockMethodCallHandler(pairingChannel, (call) async {
        if (call.method == 'prepare') return true;
        return 'synth-city://factory?url=${Uri.encodeComponent(_b)}&id=$id&v=1';
      });
      addTearDown(
        () => messenger.setMockMethodCallHandler(pairingChannel, null),
      );
      await _add(t);
      await _tap(t, 'Scan QR code');
      expect(find.textContaining('not the factory'), findsOneWidget);
      id = _other;
      await _tap(t, 'Scan QR code');
      expect(find.text(_b), findsOneWidget);
      await t.pump(const Duration(minutes: 1));
      expect(wire.log, ['$_b$_status', '$_b$_status']);
      expect(wire.disk, '[]');
      await _tap(t, 'Cancel');
      expect(wire.opened, isEmpty);
      expect(wire.disk, '[]');
      await _add(t);
      await _tap(t, 'Scan QR code');
      await _tap(t, 'Add');
      expect(wire.opened.single.origin, _b);
      final entry = (jsonDecode(wire.disk) as List).single;
      expect(entry['instance_id'], _other);
      expect(entry['sign_in_state'], 'signed_out');
      expect(entry['name'], isNull);
    },
  );

  testWidgets(
    'typing supersedes scanner preparation and cancelled scans leave it available',
    (t) async {
      final wire = _Wire();
      await _open(t, wire, origins: []);
      final messenger = t.binding.defaultBinaryMessenger;
      final pending = Completer<bool>();
      var calls = 0;
      messenger.setMockMethodCallHandler(pairingChannel, (call) async {
        if (call.method == 'scan') {
          calls++;
          return null;
        }
        return pending.future;
      });
      addTearDown(
        () => messenger.setMockMethodCallHandler(pairingChannel, null),
      );
      await _add(t);
      await _tap(t, 'Scan QR code');
      await t.enterText(find.byType(TextField), _b);
      pending.complete(true);
      await t.pumpAndSettle();
      expect(calls, 0);
      await _tap(t, 'Scan QR code');
      expect(calls, 1);
      messenger.setMockMethodCallHandler(pairingChannel, (_) async => false);
      await _tap(t, 'Scan QR code');
      expect(find.textContaining('downloading'), findsOneWidget);
      messenger.setMockMethodCallHandler(
        pairingChannel,
        (_) async => throw PlatformException(code: 'unavailable'),
      );
      await _tap(t, 'Scan QR code');
      expect(find.textContaining('Scanner unavailable'), findsOneWidget);
      expect(wire.log, isEmpty);
      await _tap(t, 'Check address');
      expect(find.text('Add this factory?'), findsOneWidget);
      expect(wire.log, ['$_b$_status']);
    },
  );

  testWidgets('refusals leave no entry and disabled phone sign-in persists', (
    t,
  ) async {
    final wire = _Wire();
    await _open(t, wire, origins: []);
    await _add(t);
    for (final (response, reason) in [
      (const FactoryResponse(404, []), 'needs Synth City 4.5 or later'),
      (_reply(enabled: false), 'has sign-in off'),
      (ok({'signin_enabled': true}), 'valid sign-in status'),
    ]) {
      wire.intercept = (_) => response;
      await _check(t, _b);
      expect(find.textContaining(reason), findsOneWidget);
      expect(wire.disk, '[]');
    }
    wire.intercept = (uri) => uri.path == _status ? _reply(phone: false) : null;
    await _check(t, _b);
    expect(wire.log, List.filled(4, '$_b$_status'));
    await _tap(t, 'Add');
    expect(wire.opened, isEmpty);
    expect(find.text('Sign-in from a phone is not enabled'), findsOneWidget);
    expect(jsonDecode(wire.disk).single['phone_disabled'], true);
    await _add(t);
    await _check(t, _b);
    expect(find.textContaining('already in Factories'), findsOneWidget);
    expect(wire.log.where((s) => s.endsWith(_status)), hasLength(4));
  });

  testWidgets(
    'a full list cannot evict the previous address of a matching factory',
    (t) async {
      final wire = _Wire();
      wire.intercept = (uri) => uri.path == _status ? _reply(id: _id) : null;
      await _open(
        t,
        wire,
        origins: [for (var i = 1; i < 8; i++) 'https://station$i.invalid', _a],
      );
      final before = wire.disk;
      wire.log.clear();
      await _add(t);
      await _check(t, _b);
      expect(find.textContaining('Remove another factory'), findsOneWidget);
      expect(wire.log, ['$_b$_status']);
      expect(wire.disk, before);
      expect(wire.signed, {_a});
    },
  );

  for (final remove in [false, true]) {
    testWidgets('same instance at a different port, remove old = $remove', (
      t,
    ) async {
      final wire = _Wire()..signed.add(_b);
      wire.intercept = (uri) => uri.path == _status ? _reply(id: _id) : null;
      await _open(t, wire, origins: [_a]);
      wire.log.clear();
      await _add(t);
      await _check(t, _b);
      expect(
        find.textContaining('Atlas Factory at a new address'),
        findsOneWidget,
      );
      expect(wire.log, ['$_b$_status']);
      expect(wire.signed, {_a, _b});
      await _tap(t, 'Add');
      expect(wire.signed, {_a});
      expect(wire.opened, isEmpty);
      expect(find.text('Remove the old address?'), findsOneWidget);
      expect(jsonDecode(wire.disk), hasLength(2));
      await _tap(t, remove ? 'Remove' : 'Cancel');
      expect(wire.signed, {if (!remove) _a});
      expect(wire.log.where((s) => s.endsWith(AuthPost.signOut.path)), [
        if (remove) '$_a${AuthPost.signOut.path}',
      ]);
      expect(wire.log, isNot(contains('$_b$_overview')));
      expect(jsonDecode(wire.disk).first['instance_id'], _id);
    });
  }

  for (final mode in Brightness.values) {
    for (final scale in [1.0, 2.0]) {
      testWidgets(
        'Add factory at 390dp ${mode.name} text $scale',
        (t) async {
          t.view.devicePixelRatio = 1;
          t.view.physicalSize = const Size(390, 844);
          t.platformDispatcher.textScaleFactorTestValue = scale;
          addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
          addTearDown(t.view.reset);
          final wire = _Wire();
          await _open(t, wire, origins: [_a], brightness: mode);
          final suffix = scale == 1 ? '' : '_200pct';
          Future<void> capture(String state) => expectLater(
            find.byKey(_frame),
            matchesGoldenFile(
              'goldens/factory_${state}_${mode.name}$suffix.png',
            ),
          );

          await _add(t);
          await capture('add');
          wire.intercept = (_) => _reply(enabled: false);
          await _check(t, _b);
          await capture('refusal');
          wire.intercept = null;
          await _check(t, _b);
          await capture('confirm');
          await _tap(t, 'Cancel');
          await _add(t);
          wire.intercept = (uri) =>
              uri.path == _status ? _reply(id: _id, phone: false) : null;
          await _check(t, _b);
          await capture('move');
          await _tap(t, 'Add');
          await _tap(t, 'Cancel');
          await capture('phone_off');
        },
        variant: TargetPlatformVariant.only(TargetPlatform.android),
      );
    }
  }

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
