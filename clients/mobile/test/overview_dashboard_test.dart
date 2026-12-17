import 'dart:async';
import 'dart:convert';
import 'dart:ui' show SemanticsAction;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/campaign_headline.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/overview_controller.dart';
import 'package:synth_mobile/overview_dashboard.dart';
import 'package:synth_mobile/read_components.dart';
import 'package:synth_mobile/relative_time.dart' show compactLocalTime;

import 'factory_fixture.dart';
import 'overview_campaign_fixture.dart';

const _counts = {
  'total': 24,
  'attention': 3,
  'review': 2,
  'active': 10,
  'queued': 1,
  'finished': 6,
  'unknown': 2,
  // Older controllers can omit waiting, split and deferred.
};

const _tiles = [
  ('attention', 'Needs attention', 3),
  ('review', 'In review', 2),
  ('active', 'Active', 10),
  ('queued', 'Queued', 1),
  ('split', 'Split', 0),
  ('waiting', 'Waiting', 0),
  ('deferred', 'Deferred', 0),
  ('finished', 'Finished', 6),
  ('unknown', 'Unknown', 2),
];

class _Observation implements FactoryTransport {
  _Observation(this.observed);
  DateTime observed;
  Map<String, int> counts = _counts;
  Map<String, Object?>? evidence;
  int status = 200;
  int reads = 0;
  FutureOr<FactoryResponse> Function(Uri)? campaignRead;
  FutureOr<FactoryResponse> Function(Uri)? workRead;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path == '/api/v1/status') return const FactoryResponse(404, []);
    if (uri.path == '/api/v1/factory/work-items') {
      return workRead?.call(uri) ?? const FactoryResponse(503, []);
    }
    if (uri.path == campaignListPath || uri.path.endsWith('/summary')) {
      if (campaignRead != null) return campaignRead!(uri);
      if (uri.path == campaignListPath) return liveCampaignPage(const []);
      throw StateError('Unexpected read: $uri');
    }
    reads++;
    if (status != 200) return FactoryResponse(status, []);
    return FactoryResponse(
      200,
      utf8.encode(
        jsonEncode({
          'schema_version': 1,
          'generated_at': observed.toUtc().toIso8601String(),
          'counts': counts,
          ...(evidence ?? quietAttention(observed)),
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
  ValueChanged<int>? openCampaign,
  ValueChanged<int>? openItem,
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
          openWork: (category, {campaignId}) {
            if (openWork == null) fail('Unexpected navigation');
            openWork(category);
          },
          openCampaign: openCampaign ?? (_) => fail('Unexpected campaign navigation'),
          openItem: openItem ?? (_) => fail('Unexpected item navigation'),
          changeController: () => fail('Unexpected controller change'),
        ),
      ),
    ),
  );
}

Finder _tile(String category) => find.byKey(ValueKey('tile-$category'));
Finder _number(String category) => find.byKey(ValueKey('count-$category'));

void main() {
  testWidgets('a partial preview keeps verified item links but never issues an all-clear', (t) async {
    final wire = _Observation(t.binding.clock.now())
      ..counts = {for (final key in _counts.keys) key: 0}
      ..evidence = {
        ...quietAttention(t.binding.clock.now()),
        'reminder_attention_complete': false,
        'reminder_attention': [
          for (var n = 1; n <= 4; n++)
            {'kind': 'workspace_release', 'scope_id': 9, 'work_item_id': n + 20,
             'issue_number': n, 'reminder_count': 3, 'reminder_cap': 3},
        ],
      };
    final controller = _controller(t, wire);
    final opened = <int>[];
    await controller.refresh();
    await _open(t, controller, scale: 2, openItem: opened.add);
    final clear = find.text('No work items need attention or review.');
    expect(clear, findsNothing);
    expect(find.text('Other reasons unknown · observation is incomplete.'), findsOneWidget);
    expect(find.textContaining('Workspace release overdue'), findsNWidgets(3));
    for (var n = 1; n <= 3; n++) {
      final label = find.text('Workspace release overdue · #$n');
      await Scrollable.ensureVisible(t.element(label), alignment: .5);
      await t.pumpAndSettle();
      await t.tap(label.hitTestable());
      expect(opened.last, n + 20);
    }
    expect(wire.reads, 1);
    wire.status = 503;
    await controller.refresh();
    await t.pump();
    expect(find.text('Reasons unknown · observation is stale.'), findsOneWidget);
    expect(find.textContaining('Workspace release overdue'), findsNothing);
    expect(clear, findsNothing);
    wire.status = 200;
    wire.evidence = {}; // Older controller: unreported is not empty.
    await controller.refresh();
    await t.pump();
    expect(find.text('Reasons unknown · observation is incomplete.'), findsOneWidget);
    expect(clear, findsNothing);
  });

  testWidgets('only live team summaries supply team-specific headlines', (
    t,
  ) async {
    final requests = <Uri>[];
    var empty = false;
    final wire = _Observation(t.binding.clock.now())
      ..campaignRead = (uri) {
        requests.add(uri);
        if (uri.path == campaignListPath) {
          expect(uri.queryParameters['status'], 'live');
          if (empty) return liveCampaignPage([]);
          if (uri.queryParameters['cursor'] == 'next') {
            return liveCampaignPage([
              liveCampaignRow(22, 3),
              liveCampaignRow(33, 2, status: 'finishing'),
              liveCampaignRow(44, 3, status: 'finished'),
            ]);
          }
          return liveCampaignPage([liveCampaignRow(11, 1)], next: 'next');
        }
        final team = int.parse(uri.pathSegments[4]);
        expect(uri.hasQuery, isFalse);
        return ok({
          'preset_id': team,
          'campaign': switch (team) {
            1 => {...teamCampaign(), 'backlog_stale': true},
            2 => teamCampaign(status: 'finishing', done: 0, scope: null, closed: 0),
            _ => teamCampaign(done: 0, scope: 0, closed: 0),
          },
        });
      };
    final controller = _controller(t, wire);
    await controller.refresh();
    final opened = <int>[];
    await _open(t, controller, openCampaign: opened.add);
    expect(requests.map((u) => u.path), [
      campaignListPath,
      campaignListPath,
      '/api/v1/agent-teams/presets/1/summary',
      '/api/v1/agent-teams/presets/3/summary',
      '/api/v1/agent-teams/presets/2/summary',
    ]);
    expect(t.getTopLeft(find.text('Observed just now')).dy,
        lessThan(t.getTopLeft(find.text('Needs you')).dy));
    expect(t.getBottomLeft(_tile('attention')).dy,
        lessThan(t.getTopLeft(find.text('Active campaigns')).dy));
    expect(find.text('Crew 1 · #1'), findsOneWidget);
    expect(find.text('12 of 18 done'), findsOneWidget);
    expect(find.text('6 closed without delivery'), findsOneWidget);
    expect(find.text('Backlog observation is stale'), findsOneWidget);
    expect(find.text('Crew 2 · #2'), findsOneWidget);
    expect(find.text('0 of 0 done'), findsOneWidget);
    expect(find.byType(LinearProgressIndicator), findsOneWidget);
    expect(find.text('0 done'), findsOneWidget);
    expect(find.text('scope unknown'), findsOneWidget);
    expect(find.text('0 closed without delivery'), findsNothing);
    for (final (label, id) in [('Crew 1 · #1', 11), ('Crew 3 · #3', 22), ('Crew 2 · #2', 33)]) {
      final team = find.text(label);
      await t.ensureVisible(team);
      await t.pump();
      final card = find.bySemanticsLabel(RegExp('^$id, Milestone, '));
      expect(t.getSemantics(card).getSemanticsData().hasAction(SemanticsAction.tap), isTrue);
      await t.tap(team);
      expect(opened.last, id);
    }
    empty = true;
    await controller.refresh();
    await t.pump();
    expect(find.textContaining('Active campaign'), findsNothing);
    expect(find.textContaining('scope unknown'), findsNothing);
    expect(t.widget<Text>(_number('attention')).data, '3');
  });

  testWidgets('partial, failed and denied campaign reads do not invent counts', (
    t,
  ) async {
    final wire = _Observation(t.binding.clock.now());
    final controller = _controller(t, wire);
    final slow = Completer<FactoryResponse>();
    var listStatus = 503, firstTeamStatus = 200;
    wire.campaignRead = (uri) {
      if (uri.path == campaignListPath) {
        return listStatus == 200
            ? liveCampaignPage([liveCampaignRow(1, 1), liveCampaignRow(2, 2)])
            : FactoryResponse(listStatus, []);
      }
      if (uri.path.endsWith('/1/summary')) {
        return firstTeamStatus == 200
            ? ok({'preset_id': 1, 'campaign': teamCampaign()})
            : FactoryResponse(firstTeamStatus, []);
      }
      return slow.future;
    };
    await controller.refresh();
    await _open(t, controller);
    expect(find.text('Campaign progress unavailable'), findsOneWidget);
    expect(find.text('12 of 18 done'), findsNothing);
    listStatus = 200;
    final reading = controller.refresh();
    expect(t.widget<Text>(_number('attention')).data, '3');
    slow.complete(const FactoryResponse(503, []));
    await reading;
    await t.pump();
    expect(find.text('12 of 18 done'), findsOneWidget);
    expect(find.text('Campaign progress unavailable'), findsOneWidget);
    expect(find.text('Live'), findsOneWidget);

    listStatus = 503;
    await controller.refresh();
    await t.pump();
    expect(find.text('Campaign progress is stale · refresh failed'), findsOneWidget);
    expect(find.text('12 of 18 done'), findsOneWidget);
    expect(find.byType(ReadStaleBanner), findsOneWidget);
    final staleCard = find.bySemanticsLabel(RegExp('^1, Milestone, '));
    expect(t.getSemantics(staleCard).getSemanticsData().hasAction(SemanticsAction.tap), isFalse);
    expect(t.widget<Text>(_number('attention')).data, '3');
    listStatus = 200;
    firstTeamStatus = 401;
    await controller.refresh();
    await t.pump();
    expect(find.byTooltip(RegExp('Observation time')), findsNothing);
    expect(find.text('Sign-in required'), findsOneWidget);
    expect(find.text('12 of 18 done'), findsNothing);
    expect(_tile('attention'), findsNothing);
  });

  testWidgets('failed team progress is retained only for the same live identity', (
    t,
  ) async {
    final wire = _Observation(t.binding.clock.now());
    final controller = _controller(t, wire);
    var status = 200, done = 2, campaignId = 11, teamId = 1;
    wire.campaignRead = (uri) {
      if (uri.path == campaignListPath) {
        return liveCampaignPage([liveCampaignRow(campaignId, teamId)]);
      }
      return status == 200
          ? ok({'preset_id': teamId, 'campaign': teamCampaign(done: done)})
          : FactoryResponse(status, []);
    };
    await controller.refresh();
    final opened = <int>[];
    await _open(t, controller, openCampaign: opened.add);
    final stale = find.text('Campaign progress is stale · refresh failed');
    final unavailable = find.text('Campaign progress unavailable');
    Future<void> refresh() async {
      await controller.refresh();
      await t.pump();
    }

    status = 503;
    await refresh();
    expect(find.text('2 of 18 done'), findsOneWidget);
    expect(stale, findsOneWidget);
    expect(find.byType(ReadStaleBanner), findsOneWidget);
    expect(unavailable, findsNothing);
    await t.tap(find.text('2 of 18 done'));
    expect(opened, [11]);
    expect(find.text('Live'), findsOneWidget);
    status = 200;
    done = 5;
    await refresh();
    expect(find.text('5 of 18 done'), findsOneWidget);
    expect(stale, findsNothing);
    expect(find.byType(ReadStaleBanner), findsNothing);

    status = 503;
    campaignId = 12;
    await refresh();
    expect(find.text('5 of 18 done'), findsNothing);
    expect(unavailable, findsOneWidget);
    expect(stale, findsNothing);
    status = 200;
    await refresh();
    expect(find.text('5 of 18 done'), findsOneWidget);
    status = 503;
    teamId = 2;
    await refresh();
    expect(find.text('Crew 2 · #2'), findsOneWidget);
    expect(find.text('5 of 18 done'), findsNothing);
    expect(unavailable, findsOneWidget);
    expect(stale, findsNothing);
  });

  testWidgets('backoff keeps every team label without borrowing progress', (t) async {
    final wire = _Observation(t.binding.clock.now());
    final controller = _controller(t, wire);
    var limited = false;
    final summaryReads = <String>[];
    wire.campaignRead = (uri) {
      if (uri.path == campaignListPath) {
        return liveCampaignPage([
          liveCampaignRow(11, 1),
          liveCampaignRow(22, 2),
          if (limited) liveCampaignRow(33, 3),
        ]);
      }
      summaryReads.add(uri.path);
      if (limited) return const FactoryResponse(429, [], retryAfter: '60');
      final id = int.parse(uri.pathSegments[4]);
      return ok({'preset_id': id, 'campaign': teamCampaign(done: id)});
    };
    await controller.refresh();
    await _open(t, controller);
    summaryReads.clear();
    limited = true;
    await controller.refresh();
    await t.pump();
    expect(summaryReads, ['/api/v1/agent-teams/presets/1/summary']);
    expect(find.textContaining('Rate limited'), findsOneWidget);
    final retry = find.widgetWithText(TextButton, 'Retry');
    expect(t.widget<TextButton>(retry).onPressed, isNull);
    for (final id in [1, 2, 3]) {
      final team = find.text('Crew $id · #$id');
      await t.scrollUntilVisible(team, 160);
      final card = find.ancestor(of: team, matching: find.byType(OverviewCampaignCard));
      expect(find.descendant(
        of: card, matching: find.text(id == 3 ? 'Campaign progress unavailable' : '$id of 18 done'),
      ), findsOneWidget);
      expect(find.descendant(
        of: card, matching: find.text('Campaign progress is stale · refresh failed'),
      ), id == 3 ? findsNothing : findsOneWidget);
    }
  });

  testWidgets('a broken cursor chain cannot identify exact campaign work', (
    t,
  ) async {
    final requests = <Uri>[];
    final wire = _Observation(t.binding.clock.now())
      ..campaignRead = (uri) {
        requests.add(uri);
        if (uri.path == campaignListPath) {
          expect(requests.length, lessThanOrEqualTo(2));
          return liveCampaignPage([
            liveCampaignRow(1, null),
            liveCampaignRow(2, 1),
          ], next: 'repeated');
        }
        return ok({'preset_id': 1, 'campaign': teamCampaign()});
      };
    final controller = _controller(t, wire);
    await controller.refresh();
    await _open(t, controller);
    await t.scrollUntilVisible(find.text('Some active campaigns could not be read'), 160);
    expect(find.text('12 of 18 done'), findsNothing);
    final title = find.text('Campaign #2');
    await t.ensureVisible(title);
    final card = find.bySemanticsLabel(RegExp('^Campaign #2, '));
    expect(t.getSemantics(card).getSemanticsData().hasAction(SemanticsAction.tap), isFalse);
    await t.scrollUntilVisible(find.text('Campaign work counts unknown'), 160);
    expect(_tile('total'), findsNothing);
    await t.tap(find.text('Show all time'));
    await t.pumpAndSettle();
    expect(find.text('View all 24'), findsOneWidget);
    expect(find.text('All time · Campaign scope unknown'), findsOneWidget);
  });

  testWidgets('ambiguous campaign identity and wrong-team summaries have no links', (t) async {
    final wire = _Observation(t.binding.clock.now())
      ..campaignRead = (uri) {
        if (uri.path == campaignListPath) {
          return liveCampaignPage([
            liveCampaignRow(11, 1),
            liveCampaignRow(12, 1),
            liveCampaignRow(23, 2),
          ]);
        }
        return ok({'preset_id': 1, 'campaign': teamCampaign()});
      };
    final controller = _controller(t, wire);
    await controller.refresh();
    await _open(t, controller);
    expect(find.text('12 of 18 done'), findsNothing);
    expect(find.text('Crew 1 · #1'), findsNWidgets(2));
    expect(find.text('Crew 2 · #2'), findsOneWidget);
    final missing = find.text('Campaign progress unavailable');
    expect(missing, findsNWidgets(3));
    for (final id in [11, 12, 23]) {
      final title = find.text('$id');
      await t.ensureVisible(title);
      await t.pump();
      final card = find.bySemanticsLabel(RegExp('^$id, Milestone, '));
      expect(t.getSemantics(card).getSemanticsData().hasAction(SemanticsAction.tap), isFalse);
    }
    await t.scrollUntilVisible(find.text('All time · Multiple active campaigns'), 160);
    expect(find.text('View all 24'), findsOneWidget);
  });

  testWidgets('a malformed neighbour does not poison an exact campaign link', (t) async {
    final wire = _Observation(t.binding.clock.now())
      ..campaignRead = (uri) => uri.path == campaignListPath
          ? liveCampaignPage([liveCampaignRow(11, null), liveCampaignRow(22, 2)])
          : ok({'preset_id': 2, 'campaign': teamCampaign()});
    final controller = _controller(t, wire);
    await controller.refresh();
    final opened = <int>[];
    await _open(t, controller, openCampaign: opened.add);
    expect(find.text('Some active campaigns could not be read'), findsOneWidget);
    expect(find.text('Campaign progress unavailable'), findsOneWidget);
    final unknown = find.bySemanticsLabel(RegExp('^11, Milestone, '));
    expect(t.getSemantics(unknown).getSemanticsData().hasAction(SemanticsAction.tap), isFalse);
    await t.ensureVisible(find.text('12 of 18 done'));
    await t.tap(find.text('12 of 18 done'));
    expect(opened, [22]);
  });

  testWidgets('Work switches scope without changing factory attention or rereading', (t) async {
    final requests = <Uri>[];
    final wire = _Observation(t.binding.clock.now())
      ..campaignRead = (uri) {
        return uri.path == campaignListPath
            ? liveCampaignPage([liveCampaignRow(11, 1)])
            : ok({'preset_id': 1, 'campaign': teamCampaign()});
      }
      ..workRead = (uri) {
        requests.add(uri);
        return ok(campaignWorkPage(11));
      };
    final controller = _controller(t, wire);
    await controller.refresh();
    await _open(t, controller);
    expect(find.text('Work · 11'), findsOneWidget);
    expect(find.text('View all 2'), findsOneWidget);
    expect(t.widget<Text>(_number('finished')).data, '1');
    expect(t.widget<Text>(_number('attention')).data, '3');
    await t.ensureVisible(find.text('All time'));
    await t.tap(find.text('All time'));
    await t.pumpAndSettle();
    expect(find.text('View all 24'), findsOneWidget);
    expect(t.widget<Text>(_number('finished')).data, '6');
    await t.tap(find.text('This campaign'));
    await t.pumpAndSettle();
    expect(find.text('View all 2'), findsOneWidget);
    expect(t.widget<Text>(_number('finished')).data, '1');
    expect(requests.single.queryParameters, {
      'category': 'all', 'campaign_id': '11', 'limit': '1',
    });
    expect(wire.reads, 1);
  });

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
    expect(t.getRect(find.text('Work')).center.dy,
        closeTo(t.getRect(_tile('total')).center.dy, 1));
    expect(find.text('Total'), findsNothing);
    final viewAll = find.text('View all 24');
    expect(t.getSemantics(viewAll).getSemanticsData().hasAction(SemanticsAction.tap), isTrue);
    expect(t.getSize(_tile('total')).shortestSide, greaterThanOrEqualTo(48));
    await t.tap(viewAll);
    expect(filters, ['all']);
    expect(find.text('All time · No active campaign'), findsOneWidget);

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
      expect(filters.last, category);
    }
    expect(filters, ['all', for (final entry in _tiles) entry.$1]);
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
        final colors = blueHourTheme(brightness).colorScheme;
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
          expect(text.style!.color,
              count == 0 ? colors.onSurfaceVariant : colors.onSurface);
          if (category == 'queued') {
            expect(t.getTopLeft(tile).dy, greaterThan(t.getBottomLeft(_tile('active')).dy));
          }
          if (category == 'attention' || category == 'review') {
            // A distinct shape, not just an amber tint, marks nonzero needs.
            expect(find.descendant(of: tile, matching: find.byIcon(
                category == 'attention' ? Icons.error_outline : Icons.rate_review_outlined)),
                findsOneWidget);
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
      expect(find.byType(ReadStaleBanner), findsNothing,
          reason: 'An older controller observation is not a failed read.');
      expect(find.text('Live'), findsNothing);
      expect(find.text('Read just now'), findsOneWidget);
      expect(find.text('Observed 3 h ago'), findsOneWidget);
      await t.pump(const Duration(minutes: 2));
      expect(wire.reads, 1, reason: 'Age changes must not cause another read.');
      final context = t.element(find.text('Observed 3 h ago'));
      final readStamp = 'Last successful read: ${compactLocalTime(context, read)} (local)';
      final observationStamp =
          'Observation time: ${compactLocalTime(context, wire.observed)} (local)';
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

  testWidgets('a cached overview respects a deadline inherited from another tab', (t) async {
    final now = t.binding.clock.now;
    final wire = _Observation(now())
      ..counts = {..._counts, 'attention': 0, 'review': 0};
    final client = FactoryClient(transport: wire, now: now);
    final origin = Uri.https('disposable.invalid');
    final controller = OverviewController(client, origin, clock: now);
    addTearDown(controller.dispose);
    await controller.refresh();
    wire.campaignRead = (_) => const FactoryResponse(429, [], retryAfter: '60');
    await expectLater(
      client.campaigns(origin, status: CampaignFilter.live),
      throwsA(isA<FactoryRateLimited>()),
    );
    await _open(t, controller);
    final banner = find.byType(ReadStaleBanner);
    expect(find.descendant(of: banner, matching: find.textContaining('Rate limited')), findsOneWidget);
    final retry = find.descendant(of: banner, matching: find.text('Retry'));
    expect(t.getSemantics(retry).getSemanticsData().hasAction(SemanticsAction.tap), isFalse);
    expect(find.text('No work items need attention or review.'), findsNothing);
    expect(t.widget<Text>(_number('attention')).data, '0');
    expect(find.text('Stale'), findsOneWidget);
    expect(find.byTooltip(RegExp('Observation time')), findsOneWidget);
    expect(find.byTooltip(RegExp('Last successful read')), findsOneWidget);
    expect(wire.reads, 1);
  });

  testWidgets(
    'a recent observation ages out; a failed refresh or future clock is never live',
    (t) async {
      final wire = _Observation(
        t.binding.clock.now().subtract(const Duration(seconds: 59)),
      )..counts = {..._counts, 'attention': 0, 'review': 0, 'unknown': 0};
      final controller = _controller(t, wire);
      await controller.refresh();
      await _open(t, controller);
      expect(find.text('Live'), findsOneWidget);
      final clear = find.text('No work items need attention or review.');
      expect(clear, findsOneWidget);
      expect(_tile('attention'), findsNothing);
      expect(_tile('unknown'), findsNothing);
      await t.pump(const Duration(seconds: 1));
      expect(find.text('Stale'), findsOneWidget);
      expect(clear, findsNothing);
      expect(_number('attention'), findsOneWidget);
      expect(wire.reads, 1);
      expect(find.text('Observed 1 min ago'), findsOneWidget);
      wire.observed = t.binding.clock.now();
      await controller.refresh();
      await t.pump();
      expect(find.text('Live'), findsOneWidget);
      expect(clear, findsOneWidget);
      wire.status = 503;
      await controller.refresh();
      await t.pump();
      expect(find.text('Stale'), findsOneWidget);
      expect(find.byType(ReadStaleBanner), findsOneWidget);
      expect(find.byTooltip(RegExp('Observation time')), findsOneWidget);
      expect(find.byTooltip(RegExp('Last successful read')), findsOneWidget);
      expect(clear, findsNothing);
      expect(t.widget<Text>(_number('attention')).data, '0');
      wire.status = 200;
      wire.observed = t.binding.clock.now().add(const Duration(seconds: 5));
      await controller.refresh();
      await t.pump();
      expect(find.text('Stale'), findsOneWidget);
      expect(clear, findsNothing);
      expect(find.text('Controller time is ahead'), findsOneWidget);

      wire.observed = t.binding.clock.now();
      wire.counts = Map.of(wire.counts)..remove('review');
      await controller.refresh();
      await t.pump();
      expect(clear, findsNothing, reason: 'Missing is not a confirmed zero.');
      expect(find.text('Stale'), findsOneWidget);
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
    expect(find.textContaining(RegExp('unavailable', caseSensitive: false)), findsOneWidget);
    expect(find.widgetWithText(FilledButton, 'Retry'), findsOneWidget);
    expect(_tile('attention'), findsNothing);
    expect(find.textContaining('Read just now'), findsNothing);
    expect(find.text('Live'), findsNothing);
    wire.status = 401;
    await controller.refresh();
    await t.pump();
    expect(find.text('Sign-in required'), findsOneWidget);
    expect(find.widgetWithText(FilledButton, 'Factories'), findsOneWidget);
    expect(find.text('Retry'), findsNothing);
    expect(_tile('total'), findsNothing);
  });
}
