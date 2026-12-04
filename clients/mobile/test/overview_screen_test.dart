import 'dart:async';
import 'dart:collection';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

class _Transport implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse> Function()>();
  final visits = <Uri>[];

  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) async {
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

Future<void> open(WidgetTester t, _Transport transport) async {
  await t.pumpWidget(SynthMobile(client: FactoryClient(transport: transport)));
  await t.pumpAndSettle();
}

Future<void> switchTo(WidgetTester t, String origin) async {
  await t.tap(find.byTooltip('Change controller'));
  await t.pumpAndSettle();
  await t.enterText(find.byType(TextField), origin);
  await t.tap(find.text('Connect'));
  await t.pumpAndSettle();
}

void main() {
  testWidgets(
    'overview actions and counts stay accessible at large scale after rotation',
    (t) async {
      t.view.devicePixelRatio = 1;
      t.view.physicalSize = const Size(400, 800);
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.view.reset);
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      final transport = _Transport()..replies.add(() => counts(5));
      await open(t, transport);
      addTearDown(t.platformDispatcher.clearPlatformBrightnessTestValue);
      for (final mode in Brightness.values) {
        t.platformDispatcher.platformBrightnessTestValue = mode;
        await t.pumpAndSettle();
        expect(Theme.of(t.element(find.byType(Scaffold))).brightness, mode);
        for (final size in [const Size(400, 800), const Size(800, 400)]) {
          t.view.physicalSize = size;
          await t.pumpAndSettle();
          await t.scrollUntilVisible(
            find.byKey(const ValueKey('count-attention')),
            180,
          );
          await t.pumpAndSettle();
          expect(t.takeException(), isNull);
          expect(
            find.bySemanticsLabel(RegExp(r'Needs attention[\s\S]*5')),
            findsOneWidget,
          );
          await expectLater(t, meetsGuideline(labeledTapTargetGuideline));
          // A scrolled viewport clips partial rows at its edges. Measure the
          // complete targets, not the visible sliver of a neighbouring row.
          for (final target in [
            ...t.widgetList<ListTile>(find.byType(ListTile)),
            ...t.widgetList<IconButton>(find.byType(IconButton)),
          ]) {
            final box = t.getSize(find.byWidget(target));
            expect(box.shortestSide, greaterThanOrEqualTo(48));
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
    await t.pumpWidget(
      SynthMobile(
        client: FactoryClient(transport: transport, now: t.binding.clock.now),
      ),
    );
    await t.pumpAndSettle();
    await t.drag(find.byType(ListView), const Offset(0, 360));
    await t.pumpAndSettle();
    expect(find.text('Stale · refresh failed'), findsOneWidget);
    expect(find.textContaining('Rate limited'), findsOneWidget);
    expect(find.text('Work items · 5'), findsOneWidget);
    await t.drag(find.byType(ListView), const Offset(0, 360));
    await t.pumpAndSettle();
    await t.pump(const Duration(minutes: 59));
    expect(transport.visits, hasLength(2));
    await t.pump(const Duration(minutes: 1));
    await t.pumpAndSettle();
    expect(transport.visits, hasLength(3));
    expect(find.text('Work items · 7'), findsOneWidget);
    expect(find.textContaining('Rate limited'), findsNothing);
  });

  testWidgets('a zero observation is data; an unsuccessful first read is not', (
    t,
  ) async {
    final transport = _Transport()
      ..replies.addAll([() => FactoryResponse(503, []), () => counts(0)]);
    await open(t, transport);
    expect(find.text('Overview unavailable'), findsOneWidget);
    expect(find.textContaining('Work items'), findsNothing);
    await t.tap(find.byTooltip('Refresh overview'));
    await t.pumpAndSettle();
    expect(find.text('Work items · 0'), findsOneWidget);
    expect(find.text('Overview unavailable'), findsNothing);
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
        final read = find.textContaining('Last successful read:');
        final stamp = t.widget<Text>(read).data!;
        await t.tap(find.byTooltip('Refresh overview'));
        await t.pumpAndSettle();
        expect(find.text('Work items · 12'), findsOneWidget);
        expect(find.text('Stale · refresh failed'), findsOneWidget);
        expect(find.text(stamp), findsOneWidget);
        await t.tap(find.byTooltip('Refresh overview'));
        await t.pumpAndSettle();
        expect(find.text('Work items · 9'), findsOneWidget);
        expect(find.text('Stale · refresh failed'), findsNothing);
      },
    );
  }

  testWidgets(
    'switch to protected origin clears data and cannot retry after 401',
    (t) async {
      final transport = _Transport()
        ..replies.addAll([() => counts(12), () => FactoryResponse(401, [])]);
      await open(t, transport);
      expect(find.text('Work items · 12'), findsOneWidget);
      await switchTo(t, 'https://second.invalid');
      await t.pump(const Duration(hours: 2));
      await t.pumpWidget(
        SynthMobile(client: FactoryClient(transport: transport)),
      );
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(find.textContaining('Work items'), findsNothing);
      expect(find.textContaining('Last successful read'), findsNothing);
      expect(find.text('Overview unavailable'), findsNothing);
      expect(
        t
            .widget<IconButton>(find.widgetWithIcon(IconButton, Icons.refresh))
            .onPressed,
        isNull,
      );
      expect(transport.visits.map((uri) => uri.host), [
        '127.0.0.1',
        'second.invalid',
      ]);
    },
  );

  testWidgets('401 at the same origin also removes the last observation', (
    t,
  ) async {
    final transport = _Transport()
      ..replies.addAll([() => counts(2), () => FactoryResponse(401, [])]);
    await open(t, transport);
    await t.tap(find.byTooltip('Refresh overview'));
    await t.pumpAndSettle();
    expect(find.text('Sign-in required'), findsOneWidget);
    expect(find.textContaining('Work items'), findsNothing);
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
    await t.tap(find.byTooltip('Refresh overview'));
    await t.pump();
    expect(
      t
          .widget<IconButton>(find.widgetWithIcon(IconButton, Icons.refresh))
          .onPressed,
      isNull,
    );
    await switchTo(t, 'https://next.invalid');
    delayed.complete(counts(99));
    await t.pumpAndSettle();
    expect(find.text('Work items · 3'), findsOneWidget);
    expect(find.text('Work items · 99'), findsNothing);
    expect(transport.visits, hasLength(3));
  });
}
