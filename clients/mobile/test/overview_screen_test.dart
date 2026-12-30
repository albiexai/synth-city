import 'dart:async';
import 'dart:collection';
import 'dart:convert';
import 'dart:io';
import 'dart:ui' show SemanticsAction;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';
import 'package:synth_mobile/read_components.dart';
import 'package:synth_mobile/relative_time.dart' show compactLocalTime;

import 'overflow_actions.dart';
import 'factory_fixture.dart' show ok, quietAttention;
import 'recent_history_fixture.dart';
import 'overview_campaign_fixture.dart';
import 'version_line.dart';

class _Transport implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse> Function()>();
  final visits = <Uri>[];
  FutureOr<FactoryResponse> Function(Uri)? campaignRead;
  FactoryResponse health = const FactoryResponse(404, []);

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path == '/api/v1/status') return const FactoryResponse(404, []);
    if (uri.path == '/health') return health;
    if (uri.path == '/api/v1/auth/status') {
      return ok({
        'instance_id': '6033ba6a-cc31-4153-bfff-7dd22a7${uri.port}',
        'signin_enabled': false,
        'device_flow_enabled': false,
      });
    }
    if (uri.path == campaignListPath || uri.path.endsWith('/summary')) {
      if (campaignRead != null) return campaignRead!(uri);
      if (uri.path == campaignListPath) return liveCampaignPage(const []);
      throw StateError('Unexpected read: $uri');
    }
    visits.add(uri);
    return replies.removeFirst()();
  }

  @override
  void close() {}
}

FactoryResponse counts(int attention) => FactoryResponse(
  200,
  utf8.encode(
    jsonEncode({
      'schema_version': 1,
      'generated_at': '2026-01-01T10:00:00Z',
      ...quietAttention(DateTime.utc(2026, 1, 1, 10)),
      'counts': {
        'total': attention,
        'attention': attention,
        'queued': 0,
        'active': 0,
        'review': 0,
        'unknown': 0,
        'finished': 0,
      },
    }),
  ),
);

Finder _tile(String category) => find.byKey(ValueKey('tile-$category'));

void _expectAttention(int count) {
  expect(
    find.descendant(of: _tile('attention'), matching: find.text('$count')),
    findsOneWidget,
  );
}

Future<void> open(WidgetTester t, _Transport transport) async {
  final start = t.binding.clock.now();
  final observed = DateTime.utc(2026, 1, 1, 10);
  await t.pumpWidget(
    SynthMobile(
      client: FactoryClient(
        transport: transport,
        now: () => observed.add(t.binding.clock.now().difference(start)),
      ),
    ),
  );
  await t.pumpAndSettle();
}

Future<void> switchTo(WidgetTester t, String origin) async {
  await chooseOverflow(t, 'Factories');
  await t.pumpAndSettle();
  await t.tap(find.byTooltip('Add factory'));
  await t.pumpAndSettle();
  await t.enterText(find.byType(TextField), origin);
  await t.tap(find.text('Check address'));
  await t.pumpAndSettle();
  await t.tap(find.text('Add'));
  await t.pumpAndSettle();
}

void main() {
  setUp(mockRecentControllerHistory);
  testWidgets('401 requires sign-in, not permission or network recovery', (t) async {
    final transport = _Transport()
      ..health = FactoryResponse(200, '{"version":"$tooOldVersion"}'.codeUnits)
      ..replies.add(() => FactoryResponse(401, '{"detail":{"code":"signin_required"}}'.codeUnits));
    await open(t, transport);
    expect(find.text('Sign-in required'), findsOneWidget);
    expect(find.text('Controller too old'), findsNothing);
    expect(find.text('Not allowed'), findsNothing);
    expect(find.text('Retry'), findsNothing);
  });

  testWidgets('403 replaces old counts, names the reason and stops polling', (t) async {
    final transport = _Transport()
      ..health = FactoryResponse(200, '{"version":"$tooNewVersion"}'.codeUnits)
      ..replies.addAll([
        () => counts(5),
        () => FactoryResponse(403, '{"detail":{"code":"admin_required"}}'.codeUnits),
      ]);
    await open(t, transport);
    _expectAttention(5);
    expect(find.text('Controller too new'), findsOneWidget);
    await t.pump(const Duration(seconds: 31));
    await t.pumpAndSettle();
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text('Controller too new'), findsNothing);
    expect(find.textContaining('admin_required'), findsOneWidget);
    expect(find.text('Factories'), findsOneWidget);
    expect(find.text('Retry'), findsNothing);
    expect(_tile('attention'), findsNothing);
    await t.pump(const Duration(minutes: 2));
    expect(transport.visits, hasLength(2));
  });

  testWidgets('403 shows a plain string detail code', (t) async {
    final transport = _Transport()
      ..replies.add(() => FactoryResponse(403, '{"detail":"not_team_member"}'.codeUnits));
    await open(t, transport);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.textContaining('Reason: not_team_member'), findsOneWidget);
  });

  testWidgets('403 does not display free-form string detail', (t) async {
    final transport = _Transport()
      ..replies.add(() => FactoryResponse(403, '{"detail":"private message"}'.codeUnits));
    await open(t, transport);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.textContaining('Reason:'), findsNothing);
    expect(find.textContaining('private message'), findsNothing);
  });

  testWidgets('403 without a usable code never displays the raw body', (t) async {
    final transport = _Transport()
      ..replies.add(() => FactoryResponse(403, '{"detail":{"code":"unsafe text"}}'.codeUnits));
    await open(t, transport);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.textContaining('unsafe'), findsNothing);
    expect(find.text('Overview unavailable'), findsNothing);
  });

  testWidgets('campaign refusal leaves permitted Overview counts available', (t) async {
    final transport = _Transport()
      ..replies.add(() => counts(5))
      ..campaignRead = (_) => const FactoryResponse(403, [255]);
    await open(t, transport);
    _expectAttention(5);
    await t.scrollUntilVisible(find.text('Not allowed'), 200);
    expect(find.text('Campaign progress unavailable'), findsNothing);
  });

  for (final error in [const SocketException('offline'), HandshakeException()]) {
    testWidgets('${error.runtimeType} still offers connection recovery', (t) async {
      final transport = _Transport()..replies.add(() => throw error);
      await open(t, transport);
      expect(find.text('Overview unavailable'), findsOneWidget);
      expect(find.text('Retry'), findsOneWidget);
      expect(find.text('Not allowed'), findsNothing);
    });
  }

  for (final leaveTab in [true, false]) {
    testWidgets('interrupted Overview discovery resumes ($leaveTab)', (t) async {
      final page = Completer<FactoryResponse>();
      final discoveries = <Uri>[];
      final transport = _Transport()
        ..replies.addAll([
          () => counts(5),
          if (leaveTab)
            () => FactoryResponse(200, utf8.encode('{"presets":[]}')),
          () => counts(7),
        ])
        ..campaignRead = (uri) {
          discoveries.add(uri);
          if (discoveries.length == 1) return page.future;
          return liveCampaignPage([]);
        };
      await open(t, transport);
      _expectAttention(5);
      final lifecycle = t.binding.handleAppLifecycleStateChanged;
      if (leaveTab) {
        await t.tap(find.byKey(const ValueKey('nav-teams')));
        await t.pumpAndSettle();
      } else {
        lifecycle(AppLifecycleState.paused);
      }
      page.complete(liveCampaignPage([liveCampaignRow(1, 1)], next: 'next'));
      await t.pumpAndSettle();
      expect(discoveries, hasLength(1));
      if (leaveTab) {
        await t.tap(find.byKey(const ValueKey('nav-overview')));
      } else {
        lifecycle(AppLifecycleState.resumed);
      }
      await t.pumpAndSettle();
      expect(discoveries, hasLength(2));
      expect(discoveries.last.queryParameters.containsKey('cursor'), isFalse);
      _expectAttention(7);
    });
  }

  testWidgets(
    'overview actions and counts stay accessible at large scale after rotation',
    (t) async {
      t.view.devicePixelRatio = 1;
      t.view.physicalSize = const Size(390, 844);
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.view.reset);
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      final transport = _Transport()..replies.add(() => counts(5));
      await open(t, transport);
      addTearDown(t.platformDispatcher.clearPlatformBrightnessTestValue);
      for (final mode in Brightness.values) {
        t.platformDispatcher.platformBrightnessTestValue = mode;
        await t.pumpAndSettle();
        final overview = find.byKey(const ValueKey('nav-overview'));
        expect(Theme.of(t.element(overview)).brightness, mode);
        for (final size in [const Size(390, 844), const Size(844, 390)]) {
          t.view.physicalSize = size;
          await t.pumpAndSettle();
          // A resize preserves the old scroll offset, which can now be past
          // the attention tile. Start at the heading before searching forward.
          final scroll = t.state<ScrollableState>(find.byType(Scrollable));
          scroll.position.jumpTo(scroll.position.minScrollExtent);
          await t.pumpAndSettle();
          await t.scrollUntilVisible(_tile('attention'), 100);
          await t.pumpAndSettle();
          expect(t.takeException(), isNull);
          expect(
            find.bySemanticsLabel('Needs attention, 5, open work items'),
            findsOneWidget,
          );
          await expectLater(t, meetsGuideline(labeledTapTargetGuideline));
          // A scrolled viewport clips partial rows at its edges. Measure the
          // complete targets, not the visible sliver of a neighbouring row.
          for (final target in [
            _tile('attention'),
            find.byTooltip('More options'),
            for (final tab in ['overview', 'work', 'teams', 'campaigns'])
              find.byKey(ValueKey('nav-$tab')),
          ]) {
            final box = t.getSize(target);
            expect(
              box.shortestSide,
              greaterThanOrEqualTo(48),
              reason: '$target',
            );
          }
          await expectLater(t, meetsGuideline(textContrastGuideline));
        }
      }
      expect(transport.visits, hasLength(1));
    },
  );

  testWidgets('pull, then automatic retry respect the factory deadline', (
    t,
  ) async {
    final transport = _Transport()
      ..replies.addAll([
        () => counts(5),
        () => const FactoryResponse(429, [], retryAfter: '7200'),
        () => counts(7),
      ]);
    await open(t, transport);
    await t.drag(find.byType(RefreshIndicator), const Offset(0, 360));
    await t.pumpAndSettle();
    expect(find.text('Stale'), findsOneWidget);
    expect(find.textContaining('Rate limited'), findsOneWidget);
    final retry = find.descendant(of: find.byType(ReadStaleBanner), matching: find.text('Retry'));
    expect(t.getSemantics(retry).getSemanticsData().hasAction(SemanticsAction.tap), isFalse);
    await t.tap(retry);
    _expectAttention(5);
    await t.drag(find.byType(RefreshIndicator), const Offset(0, 360));
    await t.pumpAndSettle();
    await t.pump(const Duration(minutes: 59));
    expect(transport.visits, hasLength(2));
    await t.pump(const Duration(minutes: 1));
    await t.pumpAndSettle();
    expect(transport.visits, hasLength(3));
    _expectAttention(7);
    expect(find.textContaining('Rate limited'), findsNothing);
  });

  testWidgets('a zero observation is data; an unsuccessful first read is not', (
    t,
  ) async {
    final transport = _Transport()
      ..replies.addAll([() => FactoryResponse(503, []), () => counts(0)]);
    await open(t, transport);
    expect(find.text('Overview unavailable'), findsOneWidget);
    expect(_tile('attention'), findsNothing);
    await t.tap(find.text('Retry'));
    await t.pumpAndSettle();
    expect(find.text('No work items need attention or review.'), findsOneWidget);
    expect(_tile('attention'), findsNothing);
    expect(find.text('View all 0'), findsOneWidget);
    expect(find.text('Overview unavailable'), findsNothing);
  });

  testWidgets('a first-read backoff disables Retry until the shared deadline', (
    t,
  ) async {
    final transport = _Transport()
      ..replies.addAll([
        () => const FactoryResponse(429, [], retryAfter: '60'),
        () => counts(4),
      ]);
    await open(t, transport);
    expect(find.textContaining('Rate limited'), findsOneWidget);
    final retry = find.text('Retry');
    expect(
      t.getSemantics(retry).getSemanticsData().hasAction(SemanticsAction.tap),
      isFalse,
    );
    await t.tap(retry);
    await t.pump(const Duration(seconds: 59));
    expect(transport.visits, hasLength(1));
    await t.pump(const Duration(seconds: 1));
    await t.pumpAndSettle();
    _expectAttention(4);
    expect(transport.visits, hasLength(2));
  });

  for (final failure in ['disconnect', '503']) {
    testWidgets(
      '$failure retains counts and original last successful read; refresh recovers',
      (t) async {
        final transport = _Transport()
          ..replies.addAll([
            () => counts(12),
            () => failure == '503'
                ? FactoryResponse(503, [])
                : throw const SocketException('disconnected'),
            () => counts(9),
          ]);
        await open(t, transport);
        final context = t.element(_tile('attention'));
        final stamp = 'Last successful read: ${compactLocalTime(context, DateTime.utc(2026, 1, 1, 10))} (local)';
        expect(find.byTooltip(RegExp('Last successful read')), findsNothing);
        await t.pump(const Duration(seconds: 5));
        await refreshVisible(t);
        _expectAttention(12);
        expect(find.text('Stale'), findsOneWidget);
        expect(find.byTooltip(stamp), findsOneWidget);
        final retry = find.descendant(of: find.byType(ReadStaleBanner), matching: find.text('Retry'));
        await t.tap(retry);
        await t.pumpAndSettle();
        _expectAttention(9);
        expect(find.text('Live'), findsOneWidget);
        expect(find.byType(ReadStaleBanner), findsNothing);
      },
    );
  }

  testWidgets(
    'anonymous loopback 401 offers a sign-in check and lets you switch factories',
    (t) async {
      final transport = _Transport()
        ..replies.addAll([
          () => counts(12),
          () => FactoryResponse(401, utf8.encode('{"detail":{"code":"signin_required"}}')),
          () => counts(3),
        ]);
      await open(t, transport);
      _expectAttention(12);
      await switchTo(t, 'http://127.0.0.1:18766');
      await t.pump(const Duration(hours: 2));
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(find.text('Check sign-in'), findsOneWidget);
      expect(find.text('Retry'), findsNothing);
      expect(_tile('attention'), findsNothing);
      expect(_tile('total'), findsNothing);
      expect(find.byTooltip(RegExp('Observation time')), findsNothing);
      expect(find.byTooltip(RegExp('Last successful read')), findsNothing);
      expect(find.text('Overview unavailable'), findsNothing);
      await expectRefreshDisabled(t);
      await chooseOverflow(t, 'Factories');
      await t.pumpAndSettle();
      await t.tap(find.byTooltip('Add factory'));
      await t.pumpAndSettle();
      expect(find.byType(TextField), findsOneWidget);
      await t.enterText(find.byType(TextField), 'http://127.0.0.1:18767');
      await t.tap(find.text('Check address'));
      await t.pumpAndSettle();
      await t.tap(find.text('Add'));
      await t.pumpAndSettle();
      _expectAttention(3);
      expect(find.text('Sign-in required'), findsNothing);
      expect(transport.visits.map((uri) => uri.port), [18765, 18766, 18767]);
    },
  );

  testWidgets('401 at the same origin also removes the last observation', (
    t,
  ) async {
    final transport = _Transport()
      ..replies.addAll([() => counts(0), () => FactoryResponse(401, [])]);
    await open(t, transport);
    final clear = find.text('No work items need attention or review.');
    expect(clear, findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Sign-in required'), findsOneWidget);
    expect(_tile('attention'), findsNothing);
    expect(clear, findsNothing);
    expect(find.byTooltip(RegExp('Observation time')), findsNothing);
    expect(_tile('total'), findsNothing);
    expect(find.textContaining('Stale'), findsNothing);
  });

  testWidgets('late response from old origin cannot replace new observation', (
    t,
  ) async {
    final delayed = Completer<FactoryResponse>();
    final transport = _Transport()
      ..replies.addAll([
        () => counts(12),
        () => delayed.future,
        () => counts(3),
      ]);
    await open(t, transport);
    await tapRefresh(t);
    await expectRefreshDisabled(t);
    await switchTo(t, 'http://127.0.0.1:18768');
    delayed.complete(counts(99));
    await t.pumpAndSettle();
    _expectAttention(3);
    expect(find.text('99'), findsNothing);
    expect(transport.visits, hasLength(3));
  });
}
