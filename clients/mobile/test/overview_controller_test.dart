import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/campaign_headline.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/overview_controller.dart';

import 'factory_fixture.dart';
import 'overview_campaign_fixture.dart';

class _Delayed implements FactoryTransport {
  final pending = <Completer<FactoryResponse>>[];
  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) {
    if (uri.path == campaignListPath) {
      return Future.value(liveCampaignPage(const []));
    }
    if (uri.path == '/api/v1/status') {
      return Future.value(const FactoryResponse(404, []));
    }
    final completer = Completer<FactoryResponse>();
    pending.add(completer);
    return completer.future;
  }

  @override
  void close() {}
}

class _CampaignReads implements FactoryTransport {
  var rows = [liveCampaignRow(101, 7)];
  String? next;
  int? total;
  var summaryStatus = 200;
  final workReads = <Uri>[];
  FactoryResponse? workReply;
  int? scope = 10;
  final summaries = <int>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path == '/api/v1/status') return const FactoryResponse(404, []);
    if (uri.path == '/api/v1/factory/work-items') {
      workReads.add(uri);
      return workReply ?? ok(campaignWorkPage(101));
    }
    if (uri.path == campaignListPath) {
      if (uri.queryParameters.containsKey('cursor')) {
        return const FactoryResponse(503, []);
      }
      return liveCampaignPage(rows, next: next, total: total);
    }
    if (uri.path.endsWith('/summary')) {
      final team = int.parse(uri.pathSegments[4]);
      summaries.add(team);
      if (summaryStatus != 200) return FactoryResponse(summaryStatus, []);
      return ok({'preset_id': team, 'campaign': teamCampaign(done: 0, scope: scope)});
    }
    return ok({
      'schema_version': 1,
      'generated_at': '2026-12-05T12:00:00Z',
      'counts': {
        for (final name in ['total', 'attention', 'queued', 'active', 'review', 'unknown', 'finished'])
          name: 0,
      },
    });
  }

  @override
  void close() {}
}

OverviewController _controller(_CampaignReads wire) {
  final controller = OverviewController(FactoryClient(transport: wire), Uri.https('one.invalid'));
  addTearDown(controller.dispose);
  return controller;
}

void main() {
  testWidgets('a campaign card announces progress once and only with a known positive scope', (t) async {
    final wire = _CampaignReads();
    final controller = _controller(wire);
    var opens = 0;
    for (final scope in [10, 0, null]) {
      wire.scope = scope;
      await controller.refresh();
      await t.pumpWidget(MaterialApp(home: Scaffold(body: OverviewCampaignCard(
        headline: controller.headlines.single,
        onOpen: () => opens++,
        stale: false,
      ))));
      final label = scope == null ? '0 done' : '0 of $scope done';
      expect(find.text(label), findsOneWidget);
      expect(find.text('scope unknown'), scope == null ? findsOneWidget : findsNothing);
      expect(find.text('101'), findsOneWidget);
      expect(find.text('Milestone'), findsOneWidget);
      final card = find.bySemanticsLabel(RegExp('^101, Milestone, '));
      expect(card, findsOneWidget);
      final data = t.getSemantics(card).getSemanticsData();
      expect(data.label, contains(label));
      expect(data.value, scope == 10 ? '0%' : '');
      expect(find.byType(LinearProgressIndicator), scope == 10 ? findsOneWidget : findsNothing);
      expect(t.getSize(card).height, greaterThanOrEqualTo(48));
      await t.tap(find.text(label));
    }
    expect(opens, 3);
  });

  test('multiple live campaigns keep all-time Work without guessing a team', () async {
    final wire = _CampaignReads()..rows = [
      liveCampaignRow(101, 7), liveCampaignRow(201, 8),
    ];
    final controller = _controller(wire);
    await controller.refresh();
    expect(controller.workScope, OverviewWorkScope.multiple);
    expect(controller.workCounts, controller.observation!.counts);
    expect(wire.workReads, isEmpty);
  });

  test('unconfirmed counts never borrow a previous campaign or factory totals', () async {
    final wire = _CampaignReads();
    final controller = _controller(wire);
    await controller.refresh();
    expect(controller.workCounts!['total'], 2);
    for (final reply in [
      ok(campaignWorkPage(102)),
      ok(campaignWorkPage(101, selector: 'milestone:other')),
      ok({...campaignWorkPage(101), 'filters': {'category': 'all'}}),
      ok({...campaignWorkPage(101), 'campaign': null}),
      ok({...campaignWorkPage(101), 'total': 3}),
      ok({...campaignWorkPage(101), 'counts': null}),
      const FactoryResponse(503, []),
    ]) {
      wire.workReply = reply;
      await controller.refresh();
      expect(controller.workCounts, isNull);
      expect(controller.observation!.counts['total'], 0);
    }
    controller.selectAllTime(true);
    expect(controller.workCounts!['total'], 0);
    wire.workReply = const FactoryResponse(401, []);
    await controller.refresh();
    expect(controller.status, OverviewStatus.signInRequired);
    expect(controller.workCounts, isNull);
  });

  test('a refused campaign count leaves progress and other campaigns usable', () async {
    final wire = _CampaignReads()..workReply = const FactoryResponse(403, []);
    final controller = _controller(wire);
    await controller.refresh();
    await controller.refresh();
    expect(wire.workReads, hasLength(1));
    expect(controller.workCounts, isNull);
    expect(controller.headlines.single.progress, isNotNull);
    wire.rows = [liveCampaignRow(102, 7, status: 'finishing')];
    wire.workReply = ok(campaignWorkPage(102));
    await controller.refresh();
    expect(controller.workCampaign!.id, 102);
    expect(controller.workCounts!['total'], 2);
  });

  test('only one-to-one list identities receive a summary or link', () async {
    final wire = _CampaignReads()..rows = [
      liveCampaignRow(101, 7),
      liveCampaignRow(102, 7),
      liveCampaignRow(201, 8),
      liveCampaignRow(201, 9),
      liveCampaignRow(401, 4),
    ];
    final controller = _controller(wire);
    await controller.refresh();
    expect(wire.summaries, [7, 8, 9, 4]);
    expect(controller.headlines.map((h) => h.selector), [
      'milestone:101', 'milestone:102', 'Campaign #201', 'milestone:401',
    ]);
    expect(controller.headlines.map((h) => h.campaignId), [null, null, null, 401]);
    expect(controller.headlines.map((h) => h.progress?.done), [null, null, null, 0]);
  });

  test('retired teams and unknown statuses leave unrelated counts usable', () async {
    final wire = _CampaignReads()..rows = [
      liveCampaignRow(101, 7),
      {...liveCampaignRow(201, null), 'team': null},
      liveCampaignRow(301, 3, status: 'unfamiliar'),
      liveCampaignRow(401, 4),
      liveCampaignRow(402, 4, status: 'unfamiliar'),
    ];
    final controller = _controller(wire);
    await controller.refresh();
    expect(wire.summaries, [7, 4]);
    expect(controller.discovery, CampaignDiscovery.incomplete);
    expect(controller.headlines.map((h) => h.campaignId), [101, null, null, null, null]);
    expect(controller.headlines.map((h) => h.progress?.done), [0, null, null, null, null]);
    expect(controller.headlines.elementAt(1).team, 'Team unknown');
  });

  for (final brokenCursor in [true, false]) {
    test('incomplete discovery with broken cursor=$brokenCursor cannot reuse even matching cache', () async {
      final wire = _CampaignReads();
      final controller = _controller(wire);
      await controller.refresh();
      expect(controller.headlines.single.campaignId, 101);
      wire.next = brokenCursor ? 'missing-page' : null;
      wire.total = 2;
      await controller.refresh();
      final row = controller.headlines.single;
      expect(controller.discovery, CampaignDiscovery.incomplete);
      expect(controller.workCounts, isNull);
      expect(wire.workReads, hasLength(1));
      expect(row.selector, 'milestone:101');
      expect(row.progress, isNull);
      expect(row.campaignId, isNull);
      expect(wire.summaries, [7, 7]);
    });
  }

  test('cached true zeros survive only a same-team, same-campaign failure; 401 clears all', () async {
    final wire = _CampaignReads()..scope = 0;
    final controller = _controller(wire);
    await controller.refresh();
    wire.summaryStatus = 503;
    await controller.refresh();
    final row = controller.headlines.single;
    expect(row.stale, isTrue);
    expect(row.progress?.inScope, 0);
    expect(row.progress?.done, 0);
    wire.rows = [liveCampaignRow(101, 9)];
    await controller.refresh();
    expect(controller.headlines.single.progress, isNull);
    wire.summaryStatus = 401;
    await controller.refresh();
    expect(controller.status, OverviewStatus.signInRequired);
    expect(controller.headlines, isEmpty);
    expect(controller.observation, isNull);
  });

  test(
    'failed refresh cannot advance last success, origin switch drops data before its first reply',
    () async {
      final transport = _Delayed();
      final firstSuccess = DateTime.utc(2025, 6, 8);
      var now = firstSuccess;
      final controller = OverviewController(
        FactoryClient(transport: transport),
        Uri.https('one.invalid'),
        clock: () => now,
      );
      addTearDown(controller.dispose);
      Future<void> reply(int status, [Map<String, dynamic>? body]) async {
        // Allow the async credential source to resolve before the transport call.
        await Future<void>.delayed(Duration.zero);
        transport.pending.last.complete(
          FactoryResponse(status, utf8.encode(jsonEncode(body))),
        );
      }

      final loading = controller.refresh();
      await reply(200, {
        'schema_version': 1,
        'generated_at': '2025-06-07T10:00:00Z',
        'counts': {
          'total': 4,
          'attention': 4,
          'queued': 0,
          'active': 0,
          'review': 0,
          'unknown': 0,
          'finished': 0,
        },
      });
      await loading;
      expect(controller.lastRead, firstSuccess);
      final cached = controller.observation;
      now = now.add(const Duration(hours: 4));
      final retry = controller.refresh();
      await reply(503);
      await retry;
      expect(controller.lastRead, firstSuccess);
      expect(controller.observation, same(cached));
      controller.selectOrigin(Uri.https('two.invalid'));
      expect(controller.status, OverviewStatus.loading);
      expect(controller.observation, isNull);
      expect(controller.lastRead, isNull);
      final switching = controller.refresh();
      await reply(401);
      await switching;
      expect(controller.status, OverviewStatus.signInRequired);
      await controller.refresh();
      expect(transport.pending, hasLength(3));
    },
  );
}
