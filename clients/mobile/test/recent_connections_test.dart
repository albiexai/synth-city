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

const _status = '/api/v1/auth/status';
const _me = '/api/v1/auth/me';
const _overview = '/api/v1/factory/overview';
const _id = '6033ba6a-cc31-4153-bfff-7dd22a7802ee';
const _otherId = 'c22f4218-4ed1-4284-8aa7-84c91bfa19d2';
const _first = 'https://workshop.invalid:8443';
const _second = 'https://workshop.invalid:9443';
const _loopback = 'http://127.0.0.1:18765';

class _Transport implements FactoryTransport {
  final visits = <Uri>[];
  final stored = <String, String>{_first: 'fixture-a', _second: 'fixture-b'};
  String? refuse;
  String? instanceId = _id;
  String? offline;
  bool enabled = true, deviceFlow = true;
  FactoryResponse? authStatus;
  String? version;
  Object? signedInVersion;
  Completer<FactoryResponse>? pendingMe;
  Completer<FactoryResponse>? pendingSignOut;
  Completer<FactoryResponse>? lateName;
  Completer<FactoryResponse>? lateOverview;

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    visits.add(uri);
    if (uri.origin == offline) throw const SocketException('offline');
    final anonymous =
        uri.path == '/health' ||
        uri.path == _status ||
        uri.path.startsWith('/api/v1/auth/github/') ||
        uri.scheme == 'http';
    final expected = anonymous ? null : stored[uri.origin] ?? 'fixture-new';
    expect(
      session == expected,
      isTrue,
      reason: 'Wrong credential on ${uri.path}',
    );
    if (uri.path == AuthPost.signOut.path) {
      expect(post, isEmpty);
      return pendingSignOut?.future ?? const FactoryResponse(204, []);
    }
    if (uri.path == refuse) return const FactoryResponse(401, []);
    return switch (uri.path) {
      '/health' => ok({'status': 'running', if (version != null) 'version': version}),
      _status => authStatus ?? ok({
        'instance_id': _id,
        'signin_enabled': enabled,
        'device_flow_enabled': deviceFlow,
      }),
      _me =>
        pendingMe?.future ??
            ok({
              'instance_id': instanceId,
              'factory_name': 'Workshop ${uri.port}',
              if (signedInVersion != null) 'controller_version': signedInVersion,
            }),
      '/api/v1/status' => lateName?.future ?? const FactoryResponse(404, []),
      _overview => lateOverview?.future ?? ok(fixture('overview', 'normal')),
      campaignListPath => liveCampaignPage(const []),
      '/api/v1/auth/github/device/start' => ok({
        'user_code': 'ABCD-EFGH',
        'interval': 1,
        'expires_in': 120,
        'handle': 'synthetic',
      }),
      '/api/v1/auth/github/device/poll' => ok({'session_token': 'fixture-new'}),
      _ => throw StateError('Unexpected read: ${uri.path}'),
    };
  }

  @override
  void close() {}
}

Future<void> _select(WidgetTester t, String origin) async {
  await chooseOverflow(t, 'Factories');
  await t.pumpAndSettle();
  await t.tap(find.byTooltip('Add factory'));
  await t.pumpAndSettle();
  await t.enterText(find.byType(TextField), origin);
  await t.tap(find.text('Check address'));
  await t.pumpAndSettle();
  await t.tap(find.text('Add'));
  await t.pumpAndSettle();
  if (find.text('Remove the old address?').evaluate().isNotEmpty) {
    await t.tap(find.text('Cancel'));
    await t.pumpAndSettle();
    await t.tap(find.text(origin));
    await t.pumpAndSettle();
  }
}

void main() {
  const channel = MethodChannel('synth_mobile/recent_controllers');
  const sessions = MethodChannel('synth_mobile/sessions');
  final messenger =
      TestWidgetsFlutterBinding.ensureInitialized().defaultBinaryMessenger;
  late String disk;
  late _Transport wire;
  final saved = jsonEncode([
    {'origin': 'http://insecure.invalid'},
    {'origin': _first, 'name': 'Outdated alias'},
  ]);
  setUp(() {
    disk = saved;
    wire = _Transport();
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'read') return disk;
      if (call.method != 'write') throw StateError('Unexpected storage method');
      disk = call.arguments as String;
      return null;
    });
    messenger.setMockMethodCallHandler(sessions, (call) async {
      final origin = call.arguments['origin'] as String;
      switch (call.method) {
        case 'read':
          return wire.stored[origin];
        case 'delete':
          wire.stored.remove(origin);
        case 'write':
          wire.stored[origin] = call.arguments['token'] as String;
        default:
          throw StateError('Unexpected session method');
      }
      return null;
    });
  });
  tearDown(() {
    messenger.setMockMethodCallHandler(channel, null);
    messenger.setMockMethodCallHandler(sessions, null);
  });
  Future<void> start(WidgetTester t) async {
    await t.pumpWidget(
      SynthMobile(
        client: FactoryClient(transport: wire, now: t.binding.clock.now),
      ),
    );
    await t.pumpAndSettle();
  }

  Iterable<String> paths() => wire.visits.map((uri) => uri.path);
  Future<void> approve(WidgetTester t) async {
    await t.tap(find.text('Sign in'));
    await t.pumpAndSettle();
    await t.pump(const Duration(seconds: 1));
    await t.pumpAndSettle();
  }

  testWidgets(
    'cold launch waits for history and authenticated identity before data',
    (t) async {
      final history = Completer<String>();
      wire.pendingMe = Completer();
      messenger.setMockMethodCallHandler(
        channel,
        (call) async => call.method == 'read' ? history.future : null,
      );
      await start(t);
      expect(wire.visits, isEmpty);
      history.complete(saved);
      await t.pumpAndSettle();
      expect(paths(), [_status, _me]);
      expect(find.text('Outdated alias'), findsNothing);
      wire.pendingMe!.complete(
        ok({'instance_id': _id, 'factory_name': 'Live workshop'}),
      );
      await t.pumpAndSettle();
      expect(find.text('Live workshop'), findsWidgets);
      expect(paths(), [_status, _me, _overview, campaignListPath]);
      expect(wire.visits.map((u) => u.origin).toSet(), {_first});
    },
  );

  for (final (value, label, warning) in [
    ('4.5.0', '4.5.0', null),
    ('4.4.0', '4.4.0', 'Controller too old'),
    ('4.7.0', '4.7.0', 'Controller too new'),
    ('dev', 'dev', null),
    (null, 'Unknown', null),
    (42, 'Unknown', null),
  ]) {
    testWidgets('restored identity supplies version $value to Overview and About', (t) async {
      wire.signedInVersion = value;
      wire.version = '3.0.0';
      await start(t);
      expect(find.text('Needs you'), findsOneWidget);
      for (final title in ['Controller too old', 'Controller too new']) {
        expect(find.text(title), warning == title ? findsOneWidget : findsNothing);
      }
      await chooseOverflow(t, 'About');
      await t.pumpAndSettle();
      expect(find.text('Controller version $label'), findsOneWidget);
      expect(paths(), [_status, _me, _overview, campaignListPath]);
    });
  }

  testWidgets('only a verified sign-in can supply a private version', (t) async {
    wire.stored.remove(_first);
    wire.signedInVersion = '4.7.0';
    await start(t);
    expect(paths(), [_status]);
    expect(find.text('Controller too new'), findsNothing);
    await approve(t);
    expect(find.text('Controller too new'), findsOneWidget);
    wire.refuse = _overview;
    await refreshVisible(t);
    expect(find.text('Sign in needed'), findsOneWidget);
    expect(find.text('Controller too new', skipOffstage: false), findsNothing);
    wire.refuse = null;
    wire.signedInVersion = null;
    await approve(t);
    await chooseOverflow(t, 'About');
    await t.pumpAndSettle();
    expect(find.text('Controller version Unknown'), findsOneWidget);
  });

  for (final (scenario, snapshot) in [
    ('fresh', null),
    ('corrupt', '[broken'),
    ('unreadable', PlatformException(code: 'storage_unavailable')),
    ('invalid-only', '[{"origin":"http://insecure.invalid"}]'),
  ]) {
    testWidgets(
      '$scenario history opens only the original anonymous loopback',
      (t) async {
        messenger.setMockMethodCallHandler(channel, (call) async {
          expect(call.method, 'read');
          if (snapshot is PlatformException) throw snapshot;
          return snapshot;
        });
        await start(t);
        expect(wire.visits.map((u) => u.origin).toSet(), {_loopback});
        expect(paths(), ['/health', _overview, '/api/v1/status', campaignListPath]);
      },
    );
  }

  testWidgets('unreachable factory does not fail over or reveal cached names', (
    t,
  ) async {
    wire.offline = _first;
    await start(t);
    expect(find.text('Not reachable from this network'), findsOneWidget);
    expect(paths(), [_status]);
    expect(wire.stored.keys, contains(_first));
    await t.tap(find.text('Factories'));
    await t.pumpAndSettle();
    expect(find.text('Outdated alias'), findsNothing);
  });

  testWidgets('forgetting active entry removes access now and on restart', (
    t,
  ) async {
    disk = jsonEncode([
      {'origin': _first},
      {'origin': _second},
    ]);
    await start(t);
    expect(find.text('Factories'), findsOneWidget);
    expect(paths(), ['/health', _overview, '/health', _overview]);
    expect(find.text('Signed in'), findsNWidgets(2));
    await t.tap(find.text(_first));
    await t.pumpAndSettle();
    expect(find.text('Workshop 8443'), findsWidgets);
    await chooseOverflow(t, 'Factories');
    await t.pumpAndSettle();
    final forget = find.byTooltip('Remove $_first');
    await t.ensureVisible(forget);
    await t.tap(forget);
    await t.pumpAndSettle();
    await t.tap(find.text('Remove'));
    await t.pumpAndSettle();
    expect(find.text('Needs you', skipOffstage: false), findsNothing);
    expect(wire.stored.keys, [_second]);
    expect(
      wire.visits.where((u) => u.path == AuthPost.signOut.path).single.origin,
      _first,
    );
    await t.pumpWidget(const SizedBox.shrink());
    wire.visits.clear();
    await start(t);
    expect(wire.visits.map((uri) => uri.origin).toSet(), {_second});
    expect(find.text('Workshop 9443'), findsWidgets);
  });

  testWidgets('late public name cannot relabel a signed selection', (t) async {
    disk = '[]';
    await start(t);
    expect(jsonDecode(disk), isEmpty);
    wire.lateName = Completer();
    const local = 'http://127.0.0.1:18766';
    await _select(t, local);
    await _select(t, _second);
    await approve(t);
    wire.lateName!.complete(
      ok({
        'instance': {'name_configured': true, 'name': 'Stale name'},
      }),
    );
    await t.pumpAndSettle();
    final entries = jsonDecode(disk) as List;
    expect(entries.map((e) => e['origin']), [_second, local]);
    expect(entries.first['name'], 'Workshop 9443');
    expect(disk, isNot(contains('Stale name')));
  });

  for (final path in [_me, _overview, campaignListPath]) {
    testWidgets(
      '401 at $path erases only this session and waits for a new tap',
      (t) async {
        wire.refuse = path;
        await start(t);
        expect(find.text('Sign in needed'), findsOneWidget);
        expect(find.text('Needs you', skipOffstage: false), findsNothing);
        expect(wire.stored.keys, [_second]);
        final previous = paths().toList();
        await t.pump(const Duration(minutes: 5));
        expect(paths(), previous);
        wire.refuse = null;
        await approve(t);
        expect(find.text('Needs you'), findsOneWidget);
        expect(wire.stored.containsKey(_first), isTrue);
        wire.refuse = _overview;
        await refreshVisible(t);
        expect(find.text('Sign in needed'), findsOneWidget);
        expect(wire.stored.keys, [_second]);
      },
    );
  }

  testWidgets('late 401 after changing ports cannot revoke another selection', (
    t,
  ) async {
    wire.signedInVersion = '4.4.0';
    await start(t);
    expect(find.text('Controller too old'), findsOneWidget);
    final late = Completer<FactoryResponse>();
    wire.lateOverview = late;
    await tapRefresh(t);
    wire.lateOverview = null;
    wire.signedInVersion = '4.6.1';
    await _select(t, _second);
    await approve(t);
    late.complete(const FactoryResponse(401, []));
    await t.pumpAndSettle();
    expect(find.text('Workshop 9443'), findsWidgets);
    expect(wire.stored.containsKey(_second), isTrue);
    expect(find.text('Controller too old'), findsNothing);
    await chooseOverflow(t, 'About');
    await t.pumpAndSettle();
    expect(find.text('Controller version 4.6.1'), findsOneWidget);
  });

  for (final id in [_otherId, null]) {
    testWidgets(
      'missing or mismatched identity ($id) never saves an unconfirmed candidate',
      (t) async {
        wire.stored.remove(_first);
        wire.instanceId = id;
        await start(t);
        expect(paths(), [_status]);
        expect(find.text(_first), findsOneWidget);
        await approve(t);
        expect(
          find.text('This is not the factory the code described'),
          findsOneWidget,
        );
        expect(wire.stored.keys, [_second]);
        expect(paths(), [
          _status,
          AuthPost.start.path,
          AuthPost.poll.path,
          _me,
          AuthPost.signOut.path,
        ]);
        expect(wire.visits.map((uri) => uri.origin).toSet(), {_first});
      },
    );
  }

  testWidgets(
    'restored mismatch signs out the saved session before local deletion',
    (t) async {
      wire.instanceId = _otherId;
      wire.pendingSignOut = Completer();
      await start(t);
      expect(wire.stored.keys, [_second]);
      expect(paths(), [_status, _me, AuthPost.signOut.path]);
      expect(wire.visits.map((uri) => uri.origin).toSet(), {_first});
      expect(
        find.text('This is not the factory the code described'),
        findsOneWidget,
      );
      wire.pendingSignOut!.completeError(const SocketException('offline'));
      await t.pumpAndSettle();
      expect(
        find.text('This is not the factory the code described'),
        findsOneWidget,
      );
    },
  );

  testWidgets('a missing sign-in route alone cannot identify an old controller', (t) async {
    wire.authStatus = const FactoryResponse(404, []);
    await start(t);
    expect(find.textContaining('does not report phone sign-in support'), findsOneWidget);
    expect(find.textContaining('Update the controller.'), findsNothing);
    wire.version = '4.4.0';
    await t.tap(find.text('Retry'));
    await t.pumpAndSettle();
    expect(find.textContaining('Update the controller.'), findsOneWidget);
    expect(paths(), [_status, '/health', _status, '/health']);
    expect(wire.stored.keys, contains(_first));
  });

  for (final enabled in [false, true]) {
    testWidgets(
      'disabled ${enabled ? 'device flow' : 'sign-in'} does not fall back to anonymous HTTPS',
      (t) async {
        wire.stored.remove(_first);
        wire.enabled = enabled;
        wire.deviceFlow = false;
        await start(t);
        expect(paths(), [_status, if (!enabled) '/health']);
        expect(
          find.textContaining(enabled ? 'not enabled' : 'sign-in off'),
          findsOneWidget,
        );
        expect(find.text('Sign in'), findsNothing);
      },
    );
  }
}
