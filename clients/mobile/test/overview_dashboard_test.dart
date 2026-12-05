import 'dart:convert';
import 'dart:ui' show SemanticsAction;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/overview_controller.dart';
import 'package:synth_mobile/overview_dashboard.dart';
import 'package:synth_mobile/read_scaffold.dart' show localStamp;

const _counts = {
  'total': 24,
  'attention': 3,
  'review': 2,
  'active': 10,
  'queued': 1,
  'finished': 6,
  'unknown': 2,
  // The v1 schema may omit waiting and split at zero.
};

const _tiles = [
  ('attention', 'Needs attention', 3),
  ('review', 'In review', 2),
  ('total', 'Total', 24),
  ('active', 'Active', 10),
  ('queued', 'Queued', 1),
  ('split', 'Split', 0),
  ('waiting', 'Waiting', 0),
  ('finished', 'Finished', 6),
  ('unknown', 'Unknown', 2),
];

class _Observation implements FactoryTransport {
  _Observation(this.observed);
  DateTime observed;
  Map<String, int> counts = _counts;
  int status = 200;
  int reads = 0;

  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) async {
    if (uri.path == '/api/v1/status') return const FactoryResponse(404, []);
    reads++;
    if (status != 200) return FactoryResponse(status, []);
    return FactoryResponse(
      200,
      utf8.encode(
        jsonEncode({
          'schema_version': 1,
          'generated_at': observed.toUtc().toIso8601String(),
          'counts': counts,
        }),
      ),
    );
  }

  @override
  void close() {}
}

OverviewController _controller(WidgetTester t, _Observation wire) {
  final now = t.binding.clock.now;
  final controller = OverviewController(
    FactoryClient(transport: wire, now: now),
    Uri.https('disposable.invalid'),
    clock: now,
  );
  addTearDown(controller.dispose);
  return controller;
}

Future<void> _open(
  WidgetTester t,
  OverviewController controller, {
  Brightness brightness = Brightness.light,
  double scale = 1,
  ValueChanged<String>? openWork,
}) async {
  t.view.devicePixelRatio = 1;
  t.view.physicalSize = const Size(390, 844);
  t.platformDispatcher.textScaleFactorTestValue = scale;
  addTearDown(t.view.reset);
  addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
  await t.pumpWidget(
    MaterialApp(
      theme: blueHourTheme(brightness),
      home: Scaffold(
        body: OverviewDashboard(
          controller: controller,
          openWork: openWork ?? (_) => fail('Unexpected navigation'),
          changeController: () => fail('Unexpected controller change'),
        ),
      ),
    ),
  );
}

Finder _tile(String category) => find.byKey(ValueKey('tile-$category'));
Finder _number(String category) => find.byKey(ValueKey('count-$category'));

void main() {
  testWidgets('urgency comes first and each whole tile opens its own filter', (
    t,
  ) async {
    final wire = _Observation(t.binding.clock.now());
    final controller = _controller(t, wire);
    await controller.refresh();
    final filters = <String>[];
    await _open(t, controller, openWork: filters.add);
    double top(Finder finder) => t.getTopLeft(finder).dy;
    expect(top(find.text('Needs you')), lessThan(top(_tile('attention'))));
    expect(top(_tile('attention')), top(_tile('review')));
    expect(top(_tile('review')), lessThan(top(find.text('Work'))));
    expect(top(find.text('Work')), lessThan(top(_tile('total'))));

    final boxes = _tiles.map((entry) => t.getRect(_tile(entry.$1))).toList();
    for (var i = 1; i < boxes.length; i++) {
      final before = boxes[i - 1];
      final after = boxes[i];
      expect(
        after.top > before.top ||
            (after.top == before.top && after.left > before.left),
        isTrue,
        reason: '${_tiles[i].$2} must follow ${_tiles[i - 1].$2}',
      );
    }
    for (final (category, label, count) in _tiles) {
      final tile = _tile(category);
      await t.ensureVisible(tile);
      await t.pump();
      expect(t.widget<Text>(_number(category)).data, '$count');
      final semantics = t.getSemantics(tile).getSemanticsData();
      expect(semantics.label, '$label, $count, open work items');
      expect(semantics.hasAction(SemanticsAction.tap), isTrue);
      expect(t.getSize(tile).shortestSide, greaterThanOrEqualTo(48));
      // Deliberately tap the padding, rather than the number or label.
      await t.tapAt(t.getRect(tile).topLeft + const Offset(8, 8));
      expect(filters.last, category == 'total' ? 'all' : category);
    }
    expect(filters, hasLength(_tiles.length));
  });

  testWidgets('resolving the last attention item mutes but keeps its filter', (
    t,
  ) async {
    final wire = _Observation(t.binding.clock.now());
    final controller = _controller(t, wire);
    await controller.refresh();
    final filters = <String>[];
    await _open(t, controller, openWork: filters.add);
    wire.counts = {..._counts, 'total': 21, 'attention': 0};
    await controller.refresh();
    await t.pump();
    final tile = _tile('attention');
    final colors = Theme.of(t.element(tile)).colorScheme;
    expect(
      t.widget<Text>(_number('attention')).style!.color,
      colors.onSurfaceVariant,
    );
    expect(
      find.semantics.byLabel('Needs attention, 0, open work items'),
      findsOne,
    );
    await t.tap(tile);
    expect(filters, ['attention']);
  });

  for (final brightness in Brightness.values) {
    testWidgets(
      '$brightness, 200%: quiet zeroes, legible roles, single column',
      (t) async {
        final wire = _Observation(t.binding.clock.now());
        final controller = _controller(t, wire);
        await controller.refresh();
        await _open(t, controller, brightness: brightness, scale: 2);
        final theme = blueHourTheme(brightness);
        final colors = theme.colorScheme;
        final roles = theme.extension<BlueHourRoles>()!;
        expect(
          t.getTopLeft(_tile('review')).dx,
          t.getTopLeft(_tile('attention')).dx,
        );
        expect(
          t.getTopLeft(_tile('review')).dy,
          greaterThan(t.getBottomLeft(_tile('attention')).dy),
        );
        for (final (category, _, count) in _tiles) {
          final tile = _tile(category);
          await t.scrollUntilVisible(tile, 120);
          await t.ensureVisible(tile);
          await t.pump();
          final text = t.widget<Text>(_number(category));
          expect(
            text.style!.fontFeatures,
            contains(const FontFeature.tabularFigures()),
          );
          final material = t.widget<Material>(
            find.descendant(of: tile, matching: find.byType(Material)),
          );
          expect(
            material.color,
            count == 0
                ? colors.surfaceContainerHighest
                : colors.surfaceContainer,
          );
          final role = roles.workCategory(category);
          if (count != 0 && role != null) {
            final box = t.widget<DecoratedBox>(
              find
                  .ancestor(
                    of: _number(category),
                    matching: find.byType(DecoratedBox),
                  )
                  .first,
            );
            expect((box.decoration as BoxDecoration).color, role.fill);
            expect(text.style!.color, role.ink);
          } else {
            expect(
              text.style!.color,
              count == 0 ? colors.onSurfaceVariant : colors.onSurface,
            );
          }
          expect(t.getSize(tile).shortestSide, greaterThanOrEqualTo(48));
          expect(t.takeException(), isNull);
        }
        await expectLater(t, meetsGuideline(labeledTapTargetGuideline));
        await expectLater(t, meetsGuideline(textContrastGuideline));
      },
    );
  }

  testWidgets(
    'successful read and observation have independent ages and local times',
    (t) async {
      final read = t.binding.clock.now();
      final wire = _Observation(read.subtract(const Duration(hours: 3)));
      final controller = _controller(t, wire);
      await controller.refresh();
      await _open(t, controller);
      expect(find.text('Stale'), findsOneWidget);
      expect(find.text('Live'), findsNothing);
      expect(find.text('Read just now'), findsOneWidget);
      expect(find.text('Observed 3 h ago'), findsOneWidget);
      await t.pump(const Duration(minutes: 2));
      expect(wire.reads, 1, reason: 'Age changes must not cause another read.');
      final readStamp = 'Last successful read: ${localStamp(read)} (local)';
      final observationStamp =
          'Observation time: ${localStamp(wire.observed)} (local)';
      expect(find.semantics.byLabel('Read 2 min ago. $readStamp'), findsOne);
      expect(
        find.semantics.byLabel('Observed 3 h ago. $observationStamp'),
        findsOne,
      );
      await t.longPress(find.text('Read 2 min ago'));
      await t.pump(const Duration(milliseconds: 200));
      expect(find.text(readStamp), findsOneWidget);
    },
  );

  testWidgets(
    'a recent observation ages out; a failed refresh or future clock is never live',
    (t) async {
      final wire = _Observation(
        t.binding.clock.now().subtract(const Duration(seconds: 59)),
      );
      final controller = _controller(t, wire);
      await controller.refresh();
      await _open(t, controller);
      expect(find.text('Live'), findsOneWidget);
      await t.pump(const Duration(seconds: 1));
      expect(find.text('Stale'), findsOneWidget);
      expect(find.text('Observed 1 min ago'), findsOneWidget);
      wire.observed = t.binding.clock.now();
      await controller.refresh();
      await t.pump();
      expect(find.text('Live'), findsOneWidget);
      wire.status = 503;
      await controller.refresh();
      await t.pump();
      expect(find.text('Stale'), findsOneWidget);
      expect(t.widget<Text>(_number('attention')).data, '3');
      wire.status = 200;
      wire.observed = t.binding.clock.now().add(const Duration(seconds: 5));
      await controller.refresh();
      await t.pump();
      expect(find.text('Stale'), findsOneWidget);
      expect(find.text('Controller time is ahead'), findsOneWidget);
    },
  );

  testWidgets('no observation does not produce counts or timestamps', (
    t,
  ) async {
    final wire = _Observation(t.binding.clock.now())..status = 503;
    final controller = _controller(t, wire);
    await _open(t, controller);
    expect(find.text('Reading overview'), findsOneWidget);
    expect(find.semantics.byLabel('Reading overview'), findsOne);
    // A long first read must not leave the UI animating or invent a count.
    await t.pumpAndSettle();
    expect(_tile('total'), findsNothing);
    await controller.refresh();
    await t.pump();
    expect(find.text('Unavailable'), findsOneWidget);
    expect(find.text('Retry'), findsOneWidget);
    expect(_tile('attention'), findsNothing);
    expect(find.textContaining('Read just now'), findsNothing);
    expect(find.text('Live'), findsNothing);
    wire.status = 401;
    await controller.refresh();
    await t.pump();
    expect(find.text('Sign-in required'), findsOneWidget);
    expect(find.text('Change controller'), findsOneWidget);
    expect(find.text('Retry'), findsNothing);
    expect(_tile('total'), findsNothing);
  });
}
