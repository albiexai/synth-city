import 'dart:async';
import 'dart:collection';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';
import 'package:synth_mobile/read_components.dart';
import 'package:synth_mobile/work_screens.dart';

import 'factory_fixture.dart';
import 'overflow_actions.dart';
import 'recent_history_fixture.dart';
import 'work_scope_fixture.dart';

final class _Queue implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse> Function(Uri)>();
  final visits = <Uri>[];
  FactoryResponse Function(Uri)? workCampaigns;
  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path == '/api/v1/status' || uri.path == '/health') {
      return const FactoryResponse(404, []);
    }
    if (uri.path.endsWith('/campaigns')) {
      return uri.queryParameters['limit'] == '1' && workCampaigns != null
          ? workCampaigns!(uri)
          : liveCampaigns();
    }
    visits.add(uri);
    return replies.removeFirst()(uri);
  }

  @override
  void close() {}
}

FactoryResponse page(
  Uri uri,
  List<int> ids, {
  String? next,
  int? total,
  Map<String, dynamic>? campaign,
  Map<int, String> categories = const {},
}) {
  final value = fixture('work-items', 'first_page');
  final template = value['items'][0] as Map<String, dynamic>;
  final team = int.tryParse(uri.queryParameters['team_id'] ?? '') ??
      (campaign == null ? 1 : 2);
  final category = uri.queryParameters['category'] ?? 'all';
  value['filters']['category'] = category;
  value['filters']['team_id'] = int.tryParse(
    uri.queryParameters['team_id'] ?? '',
  );
  if (campaign != null) {
    value['filters']['campaign_id'] = campaign['id'];
    value['campaign'] = campaign;
  }
  value['items'] = [
    for (final id in ids)
      {
        ...template,
        'category': categories[id] ?? (category == 'all' ? 'active' : category),
        'item': {
          ...template['item'] as Map,
          'id': id,
          'issue_number': id + 1000,
          'issue_title': 'Item $id',
          'dispatch_status': switch (categories[id] ?? category) {
            'finished' => 'merged',
            'attention' => 'escalated',
            'review' => 'awaiting_human_review',
            'unknown' => 'future_status',
            _ => 'dispatched',
          },
        },
        'team': {'id': team, 'name': 'Team $team'},
      },
  ];
  value['next_cursor'] = next;
  value['has_more'] = next != null;
  value['total'] = total ?? ids.length;
  return ok(value);
}

FactoryResponse roster() => ok({
  'presets': [
    {'id': 2, 'name': 'Second team'},
  ],
});

Finder key(String name) => find.byKey(ValueKey(name));
Future<void> openWork(
  WidgetTester t,
  _Queue wire, {
  String category = 'attention',
  bool fromTab = false,
}) async {
  wire.replies.addFirst((_) => ok(fixture('overview', 'normal')));
  await t.pumpWidget(
    SynthMobile(
      client: FactoryClient(transport: wire, now: t.binding.clock.now),
    ),
  );
  await t.pumpAndSettle();
  final tile = fromTab
      ? key('nav-work')
      : key('tile-${category == 'all' ? 'total' : category}');
  await t.ensureVisible(tile);
  await t.tap(tile);
  await t.pumpAndSettle();
  expect(wire.visits[1].queryParameters['category'] ?? 'all', category);
}

void main() {
  setUp(mockRecentControllerHistory);
  const scope = {'id': 42, 'selector': 'milestone:release', 'in_scope': 7, 'done': 2};

  testWidgets('Deferred count opens only deferred work', (t) async {
    final overview = fixture('overview', 'normal');
    overview['counts']['deferred'] = 1;
    overview['counts']['total'] += 1;
    final deferred = fixture('work-items', 'deferred');
    final wire = _Queue()
      ..replies.addAll([(_) => ok(overview), (_) => ok(deferred)]);
    await t.pumpWidget(
      SynthMobile(
        client: FactoryClient(transport: wire, now: t.binding.clock.now),
      ),
    );
    await t.pumpAndSettle();
    final tile = key('tile-deferred');
    await t.ensureVisible(tile);
    await t.pumpAndSettle();
    expect(
      find.descendant(of: tile, matching: find.text('Deferred')),
      findsOneWidget,
    );
    expect(t.widget<Text>(key('count-deferred')).data, '1');
    await t.tap(tile.hitTestable());
    await t.pumpAndSettle();
    expect(wire.visits.last.path, '/api/v1/factory/work-items');
    expect(wire.visits.last.queryParameters, {'category': 'deferred'});
    final id = deferred['items'].single['item']['id'];
    expect(key('work-item-$id'), findsOneWidget);
  });

  testWidgets('Work names its actual count scope and retains an explicit All time choice', (t) async {
    final wire = _Queue()
      ..workCampaigns = ((_) => liveCampaigns(rows: [liveCampaign(42, status: 'finishing')]))
      ..replies.addAll([
        (uri) => page(uri, [1, 2], campaign: scope),
        (uri) => page(uri, [3, 4], total: 348, next: 'all-time-next'),
        (uri) => page(uri, [5], total: 18),
        (uri) => page(uri, [6], total: 18),
        (uri) => page(uri, [7], campaign: scope),
      ]);
    await openWork(t, wire, category: 'all', fromTab: true);
    expect(wire.visits.last.queryParameters['campaign_id'], '42');
    expect(find.text('This campaign'), findsOneWidget);
    expect(find.text('7 issues in scope'), findsOneWidget);
    expect(find.text('release'), findsOneWidget);
    expect(find.text('Milestone'), findsOneWidget);
    expect(find.textContaining('milestone:'), findsNothing);
    expect(find.bySemanticsLabel('release, Milestone, 7 issues in scope'), findsOneWidget);
    expect(find.text('2 tracked work items match.'), findsOneWidget);

    Future<void> choose(String filter, String choice) async {
      await t.tap(key('work-$filter'));
      await t.pumpAndSettle();
      await t.tap(key('work-$filter-$choice'));
      await t.pumpAndSettle();
    }
    await choose('scope', 'all');
    expect(find.text('348 items, all time'), findsOneWidget);
    expect(find.textContaining('milestone:'), findsNothing);
    expect(wire.visits.last.queryParameters, {'category': 'all'});
    await choose('category', 'review');
    expect(find.text('All time'), findsOneWidget);
    expect(wire.visits.last.queryParameters, {'category': 'review'});

    await t.tap(key('nav-overview'));
    await t.pumpAndSettle();
    await t.tap(key('nav-work'));
    await t.pumpAndSettle();
    expect(find.text('All time'), findsOneWidget);
    await refreshVisible(t);
    expect(wire.visits.last.queryParameters, {'category': 'review'});
    expect(find.text('18 items, all time'), findsOneWidget);
    await choose('scope', 'campaign');
    expect(wire.visits.last.queryParameters, {'category': 'review', 'campaign_id': '42'});
    expect(find.bySemanticsLabel('release, Milestone, 1 item'), findsOneWidget);
    expect(find.textContaining('issues in scope'), findsNothing);
  });

  testWidgets('scope stays reachable ahead of overflowing filters at 200%', (t) async {
    await t.binding.setSurfaceSize(const Size(320, 240));
    addTearDown(() => t.binding.setSurfaceSize(null));
    t.platformDispatcher.textScaleFactorTestValue = 2;
    addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
    final wire = _Queue()
      ..replies.addAll([
        (uri) => page(uri, [1], campaign: scope),
        (uri) => page(uri, [2]),
      ]);
    final client = FactoryClient(transport: wire, now: t.binding.clock.now);
    addTearDown(client.close);
    await t.pumpWidget(MaterialApp(
      theme: blueHourTheme(Brightness.light),
      home: WorkListScreen(
        client: client,
        origin: Uri.https('controller.invalid'),
        campaignId: 42,
        category: 'attention',
        teamId: 1234567,
        onSignInRequired: () => fail('Unexpected 401'),
      ),
    ));
    await t.pumpAndSettle();
    final scopeButton = key('work-scope');
    expect(scopeButton.hitTestable(), findsOneWidget);
    expect(t.getSize(scopeButton).height, greaterThanOrEqualTo(48));
    expect(t.getRect(scopeButton).bottom, lessThanOrEqualTo(t.getRect(key('work-team')).top));
    await t.tap(scopeButton);
    await t.pumpAndSettle();
    await t.tap(key('work-scope-all'));
    await t.pumpAndSettle();
    expect(find.text('All time').hitTestable(), findsOneWidget);
    expect(wire.visits.last.queryParameters, {'category': 'attention', 'team_id': '1234567'});
    expect(t.takeException(), isNull);
  });

  testWidgets('one in-scope issue is distinct from an empty Work list', (t) async {
    final wire = _Queue()
      ..workCampaigns = ((_) => liveCampaigns(rows: [liveCampaign(42)]))
      ..replies.add((uri) => page(uri, [], campaign: {...scope, 'in_scope': 1, 'done': 0}));
    await openWork(t, wire, category: 'all', fromTab: true);
    expect(find.text('1 issue in scope'), findsOneWidget);
    expect(find.text('0 tracked work items match.'), findsOneWidget);
  });

  testWidgets('an older controller ignoring campaign_id never labels its rows as campaign work', (t) async {
    final wire = _Queue()
      ..workCampaigns = ((_) => liveCampaigns(rows: [liveCampaign(42)]))
      ..replies.add((uri) => page(uri, [1], total: 348, next: 'old'));
    await openWork(t, wire, category: 'all', fromTab: true);
    expect(wire.visits.last.queryParameters['campaign_id'], '42');
    expect(find.text('348 items, all time'), findsOneWidget);
    expect(key('work-scope'), findsNothing);
    expect(find.text('Milestone'), findsNothing);
    expect(key('work-item-1'), findsOneWidget);
  });

  testWidgets('unknown campaign scope labels the tracked count and the missing total separately', (t) async {
    final wire = _Queue()
      ..workCampaigns = ((_) => liveCampaigns(rows: [liveCampaign(42)]))
      ..replies.add((uri) => page(uri, [], campaign: {
        ...scope,
        'selector': 'future:release:rc1',
        'in_scope': null,
      }));
    await openWork(t, wire, category: 'all', fromTab: true);
    expect(find.text('future:release:rc1'), findsOneWidget);
    expect(find.bySemanticsLabel('future:release:rc1, 0 items'), findsOneWidget);
    expect(find.text('Campaign total unavailable.'), findsOneWidget);
    expect(find.text('No tracked work items'), findsOneWidget);
  });

  testWidgets('a failed scoped read can switch to All time even with discovery down', (t) async {
    final wire = _Queue()
      ..workCampaigns = ((_) => liveCampaigns(rows: [liveCampaign(42)]))
      ..replies.addAll([
        (_) => const FactoryResponse(500, []),
        (uri) => page(uri, [1]),
      ]);
    await openWork(t, wire, category: 'all', fromTab: true);
    expect(wire.visits.last.queryParameters['campaign_id'], '42');
    expect(find.text('Work items unavailable'), findsOneWidget);
    expect(key('work-count'), findsNothing);
    wire.workCampaigns = (_) => const FactoryResponse(503, []);
    await t.tap(key('work-scope'));
    await t.pumpAndSettle();
    await t.tap(key('work-scope-all'));
    await t.pumpAndSettle();
    expect(wire.visits.last.queryParameters, {'category': 'all'});
    expect(find.text('1 item, all time'), findsOneWidget);
    expect(find.text('All time'), findsOneWidget);
    expect(key('work-item-1'), findsOneWidget);
  });

  testWidgets('a refused campaign lookup waits for an explicit All time choice', (t) async {
    var lookups = 0;
    final wire = _Queue()
      ..workCampaigns = ((_) => ++lookups == 1
          ? liveCampaigns(rows: [liveCampaign(42)])
          : const FactoryResponse(403, []))
      ..replies.addAll([
        (uri) => page(uri, [1], campaign: scope),
        (uri) => page(uri, [2]),
        (uri) => page(uri, [3]),
      ]);
    await openWork(t, wire, category: 'all', fromTab: true);
    await refreshVisible(t);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text('release'), findsNothing);
    expect(key('work-item-1'), findsNothing);
    await t.pump(const Duration(minutes: 1));
    await t.pumpAndSettle();
    expect(wire.visits, hasLength(2));
    await t.tap(key('work-scope'));
    await t.pumpAndSettle();
    await t.tap(key('work-scope-all'));
    await t.pumpAndSettle();
    expect(key('work-item-2'), findsOneWidget);
    expect(wire.visits.last.queryParameters, {'category': 'all'});
    await t.pump(const Duration(seconds: 31));
    await t.pumpAndSettle();
    expect(key('work-item-3'), findsOneWidget);
    expect(lookups, 2);
  });

  testWidgets('a refused next page clears the list but leaves other filters usable', (t) async {
    final wire = _Queue()
      ..replies.addAll([
        (uri) => page(uri, [1], next: 'more', total: 2),
        (_) => const FactoryResponse(403, []),
        (uri) => page(uri, [2]),
      ]);
    await openWork(t, wire);
    await t.ensureVisible(key('work-load-more'));
    await t.tap(key('work-load-more'));
    await t.pumpAndSettle();
    expect(find.text('Not allowed'), findsOneWidget);
    expect(key('work-item-1'), findsNothing);
    expect(key('work-count'), findsNothing);
    expect(key('work-load-more'), findsNothing);
    expect(find.text('Read just now'), findsNothing);
    expect(find.text('Retry'), findsNothing);
    await expectRefreshDisabled(t);
    await t.pump(const Duration(minutes: 1));
    await t.pumpAndSettle();
    expect(wire.visits, hasLength(3));
    await t.tap(key('work-category'));
    await t.pumpAndSettle();
    await t.tap(key('work-category-review'));
    await t.pumpAndSettle();
    expect(wire.visits.last.queryParameters, {'category': 'review'});
    expect(key('work-item-2'), findsOneWidget);
    expect(find.text('Not allowed'), findsNothing);
  });

  testWidgets('a refused work item clears its details without revoking the list', (t) async {
    final detail = fixture('work-item', 'pending');
    detail['work_item']['item']['issue_title'] = 'Private detail';
    final wire = _Queue()
      ..replies.addAll([
        (uri) => page(uri, [1]),
        (_) => ok(detail),
        (_) => const FactoryResponse(403, []),
        (uri) => page(uri, [2]),
      ]);
    await openWork(t, wire);
    await t.tap(key('work-item-1'));
    await t.pumpAndSettle();
    expect(find.text('Private detail'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('Not allowed'), findsOneWidget);
    expect(find.text('Private detail'), findsNothing);
    expect(find.text('Read just now'), findsNothing);
    expect(find.text('Retry'), findsNothing);
    await t.pump(const Duration(minutes: 1));
    await t.pumpAndSettle();
    expect(wire.visits, hasLength(4));
    await t.pageBack();
    await t.pumpAndSettle();
    expect(key('work-item-2'), findsOneWidget);
  });

  testWidgets(
    'row and detail expose separate, externally opened GitHub chips',
    (t) async {
      final listing = fixture('work-items', 'first_page');
      final row = listing['items'][0] as Map<String, dynamic>;
      row['item']['issue_number'] = 1234;
      row['item']['pr_number'] = 1240;
      final detail = fixture('work-item', 'pending')..['work_item'] = row;
      final wire = _Queue()
        ..replies.addAll([(_) => ok(listing), (_) => ok(detail)]);
      const channel = MethodChannel('synth_mobile/github');
      final messenger = t.binding.defaultBinaryMessenger;
      final opened = <String>[];
      var appAvailable = true;
      messenger.setMockMethodCallHandler(channel, (call) async {
        expect(call.method, 'openExternal');
        opened.add(call.arguments as String);
        return appAvailable;
      });
      addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
      await openWork(t, wire, category: 'all');
      final tile = key('work-item-${row['item']['id']}');
      final card = find.ancestor(of: tile, matching: find.byType(ReadCard));
      for (final text in ['fixture/paused', '#1234', 'PR #1240']) {
        expect(find.descendant(of: card, matching: find.text(text)), findsOneWidget);
      }
      final detailTarget = t.getRect(tile);
      expect(detailTarget.width, greaterThanOrEqualTo(48));
      expect(detailTarget.height, greaterThanOrEqualTo(48));
      for (final chip in ['#1234', 'PR #1240']) {
        expect(detailTarget.overlaps(t.getRect(find.widgetWithText(ActionChip, chip))), isFalse);
      }

      Future<void> tapLinks() async {
        for (final (label, action, path) in [
          ('#1234', 'Open issue #1234 on GitHub', 'issues/1234'),
          ('PR #1240', 'Open pull request #1240 on GitHub', 'pull/1240'),
        ]) {
          final chip = find.widgetWithText(ActionChip, label);
          await t.ensureVisible(chip);
          expect(
            t
                .widget<Text>(
                  find.descendant(of: chip, matching: find.text(label)),
                )
                .style
                ?.fontFamily,
            'monospace',
          );
          final bounds = t.getSize(chip);
          expect(bounds.width, greaterThanOrEqualTo(48));
          expect(bounds.height, greaterThanOrEqualTo(48));
          final accessible = find.semantics.byLabel(action);
          expect(accessible, findsOne);
          if (label == '#1234') {
            await t.tap(chip);
          } else {
            t.semantics.tap(accessible);
          }
          await t.pumpAndSettle();
          expect(opened.last, 'https://github.com/fixture/paused/$path');
        }
      }

      await tapLinks();
      expect(wire.visits.length, 2); // No detail read or GitHub fetch.
      await t.ensureVisible(tile);
      await t.tap(tile);
      expect(opened.length, 2); // Item detail did not open a GitHub URL.
      await t.pumpAndSettle();
      expect(find.text('Work item'), findsOneWidget);
      await tapLinks();
      expect(opened.length, 4);
      appAvailable = false;
      await t.tap(find.text('#1234'));
      await t.pumpAndSettle();
      expect(
        find.text('No app available to open this GitHub link.'),
        findsOneWidget,
      );
      expect(wire.visits.length, 3);
    },
  );

  testWidgets(
    'invalid links leave the row navigable and numbers as plain text',
    (t) async {
      final listing = fixture('work-items', 'first_page');
      final row = listing['items'][0] as Map<String, dynamic>;
      row['repository'] = null;
      row['item']['issue_number'] = 0;
      row['item']['pr_number'] = '12';
      final detail = fixture('work-item', 'pending')..['work_item'] = row;
      final wire = _Queue()
        ..replies.addAll([(_) => ok(listing), (_) => ok(detail)]);
      await openWork(t, wire, category: 'all');
      void expectPlainNumbers() {
        for (final text in ['#0', 'PR #12']) {
          expect(find.text(text), findsOneWidget);
          expect(find.widgetWithText(ActionChip, text), findsNothing);
        }
      }

      expectPlainNumbers();
      expect(find.text('Repository not reported'), findsOneWidget);
      await t.tap(find.text('#0'));
      await t.pumpAndSettle();
      expect(wire.visits.length, 2);
      await t.tap(key('work-item-${row['item']['id']}'));
      await t.pumpAndSettle();
      expect(find.text('Repository not reported'), findsOneWidget);
      expectPlainNumbers();
    },
  );

  for (final brightness in Brightness.values) {
    testWidgets('Work shows each reported category in $brightness', (t) async {
      const categories = {
        1: 'active',
        2: 'finished',
        3: 'unknown',
        4: 'attention',
        5: 'review',
      };
      final detail = fixture('work-item', 'pending');
      detail['work_item']['item']['id'] = 5;
      detail['work_item']['category'] = 'review';
      detail['work_item']['display_state'] = {'kind': 'waiting'};
      final wire = _Queue()
        ..replies.addAll([
          (uri) => page(uri, categories.keys.toList(), categories: categories),
          (_) => ok(detail),
        ]);
      final theme = blueHourTheme(brightness);
      final client = FactoryClient(transport: wire, now: t.binding.clock.now);
      addTearDown(client.close);
      await t.pumpWidget(
        MaterialApp(
          theme: theme,
          home: WorkListScreen(
            client: client,
            origin: Uri.https('controller.invalid'),
            category: 'all',
            onSignInRequired: () => fail('Unexpected 401'),
          ),
        ),
      );
      await t.pumpAndSettle();
      final scroll = find.descendant(
        of: key('work-list'),
        matching: find.byType(Scrollable),
      );
      for (final (id, label, tone) in [
        (1, 'Active', ChipTone.success),
        (2, 'Finished', ChipTone.success),
        (3, 'Unknown', ChipTone.quiet),
        (4, 'Needs attention', ChipTone.warning),
        (5, 'In review', ChipTone.warning),
      ]) {
        final row = key('work-item-$id');
        await t.scrollUntilVisible(row.hitTestable(), 100, scrollable: scroll);
        final chip = t.widget<StatusChip>(
          find.descendant(of: row, matching: find.byType(StatusChip)),
        );
        expect(chip.tone, tone);
        if (id == 4) {
          expect(find.semantics.byLabel(RegExp('State: Needs attention')), findsOne);
          expect(find.semantics.byLabel(RegExp('Category: Needs attention')), findsNothing);
        } else {
          expect(find.semantics.byLabel(RegExp('Category: $label')), findsOne);
        }
      }

      await t.tap(key('work-item-5'));
      await t.pumpAndSettle();
      expect(find.semantics.byLabel(RegExp('State: Waiting')), findsOne);
      expect(find.semantics.byLabel(RegExp('Category: In review')), findsOne);
      expect(
        t.widget<StatusChip>(find.byType(StatusChip)).tone,
        ChipTone.warning,
      );
    });
  }

  testWidgets(
    'load more, open a disappeared item, Back preserves filter and scroll',
    (t) async {
      const cursor = 'a/+==&opaque';
      final wire = _Queue()
        ..replies.addAll([
          (uri) => page(
            uri,
            List.generate(15, (i) => i + 1),
            next: cursor,
            total: 16,
          ),
          (uri) => page(uri, [16], total: 16),
          (_) => const FactoryResponse(404, []),
        ]);
      await openWork(t, wire);
      final scroll = find
          .descendant(of: key('work-list'), matching: find.byType(Scrollable))
          .first;
      await t.scrollUntilVisible(
        key('work-load-more').hitTestable(),
        450,
        scrollable: scroll,
      );
      await t.tap(key('work-load-more'));
      await t.pumpAndSettle();
      expect(wire.visits.last.queryParameters['cursor'], cursor);
      await t.scrollUntilVisible(key('work-item-16'), 200, scrollable: scroll);
      await t.ensureVisible(key('work-item-16'));
      final offset = t.state<ScrollableState>(scroll).position.pixels;
      expect(offset, greaterThan(0));
      await t.tap(key('work-item-16'));
      await t.pumpAndSettle();
      expect(wire.visits.last.path, '/api/v1/factory/work-items/16');
      expect(find.text('Work item no longer available'), findsOneWidget);
      await t.tap(find.text('Go back'));
      await t.pumpAndSettle();
      expect(key('work-item-16'), findsOneWidget);
      expect(t.state<ScrollableState>(scroll).position.pixels, offset);
      expect(wire.visits.length, 4);
    },
  );

  testWidgets('a failed next page keeps the list and retries the same cursor', (
    t,
  ) async {
    final wire = _Queue()
      ..replies.addAll([
        (uri) => page(uri, [1], next: 'a/b?c', total: 2),
        (_) => const FactoryResponse(503, []),
        (uri) => page(uri, [2], total: 2),
      ]);
    await openWork(t, wire);
    await t.tap(key('work-load-more'));
    await t.pumpAndSettle();
    expect(key('work-item-1'), findsOneWidget);
    final retry = find.descendant(of: find.byType(ReadStaleBanner), matching: find.text('Retry'));
    await t.ensureVisible(retry);
    await t.pump();
    await t.tap(retry);
    await t.pumpAndSettle();
    expect(key('work-item-1'), findsOneWidget);
    expect(key('work-item-2'), findsOneWidget);
    expect(wire.visits[2], wire.visits[3]);
    expect(wire.visits[3].queryParameters['cursor'], 'a/b?c');
  });

  testWidgets(
    'the team picker waits for a page load and only its roster polls while open',
    (t) async {
      final slow = Completer<FactoryResponse>();
      final wire = _Queue()
        ..replies.addAll([
          (uri) => page(uri, [1], next: 'old-page', total: 2),
          (_) => slow.future,
          (_) => roster(),
          (_) => roster(),
          (uri) => page(uri, [42]),
        ]);
      await openWork(t, wire, category: 'all');
      await t.tap(key('work-load-more'));
      await t.pump();
      final oldRequest = wire.visits.last;
      await t.tap(key('work-team'));
      await t.pump();
      await t.pump(const Duration(milliseconds: 350));
      expect(wire.visits.last, oldRequest);
      slow.complete(page(oldRequest, [99]));
      await t.pumpAndSettle();
      await t.pump(const Duration(seconds: 31));
      await t.pumpAndSettle();
      expect(wire.visits.sublist(3).map((u) => u.path), [
        '/api/v1/agent-teams/presets',
        '/api/v1/agent-teams/presets',
      ]);
      await t.tap(key('team-2'));
      await t.pumpAndSettle();
      expect(wire.visits.last.queryParameters['team_id'], '2');
      expect(wire.visits.last.queryParameters.containsKey('cursor'), isFalse);
      expect(find.text('Item 42'), findsOneWidget);
      expect(find.text('Second team'), findsOneWidget);
      expect(wire.visits.where((u) => u.path.endsWith('/summary')), isEmpty);
      expect(find.text('Item 99'), findsNothing);
      expect(find.text('Item 1'), findsNothing);
      expect(find.text('Item 42'), findsOneWidget);
    },
  );

  testWidgets(
    'a rate-limited work detail keeps the shared deadline without polling the covered list',
    (t) async {
      final wire = _Queue()
        ..replies.addAll([
          (uri) => page(uri, [1]),
          (_) => const FactoryResponse(429, [], retryAfter: '90'),
          (_) => ok(fixture('work-item', 'pending')),
        ]);
      await openWork(t, wire);
      await t.tap(key('work-item-1'));
      await t.pumpAndSettle();
      expect(find.text('Work item unavailable'), findsOneWidget);
      expect(
        find.textContaining('Rate limited. Try again at '),
        findsOneWidget,
      );
      await expectRefreshDisabled(t);
      await t.pump(const Duration(seconds: 60));
      await t.drag(find.byType(ListView), const Offset(0, 450));
      await t.pumpAndSettle();
      expect(wire.visits.length, 3);
      await t.pump(const Duration(seconds: 31));
      await t.pumpAndSettle();
      expect(wire.visits.length, 4);
      expect(wire.visits.last.path, '/api/v1/factory/work-items/1');
      expect(find.text('Read just now'), findsOneWidget);
    },
  );

  testWidgets('a visible poll keeps the loaded window, cursor and scroll', (
    t,
  ) async {
    final ids = List.generate(15, (i) => i + 1);
    final wire = _Queue()
      ..replies.addAll([
        (uri) => page(uri, ids, next: 'before', total: 17),
        (uri) => page(uri, [16], next: 'old tail', total: 17),
        (uri) => page(uri, ids, next: 'after', total: 17),
        (uri) => page(uri, [42], next: 'new tail', total: 17),
        (uri) => page(uri, [43], total: 17),
      ]);
    await openWork(t, wire);
    final scroll = find
        .descendant(of: key('work-list'), matching: find.byType(Scrollable))
        .first;
    await t.scrollUntilVisible(
      key('work-load-more').hitTestable(),
      450,
      scrollable: scroll,
    );
    await t.tap(key('work-load-more'));
    await t.pumpAndSettle();
    await t.ensureVisible(key('work-item-16'));
    final offset = t.state<ScrollableState>(scroll).position.pixels;
    await t.pump(const Duration(seconds: 31));
    await t.pumpAndSettle();
    expect(key('work-item-42'), findsOneWidget);
    expect(key('work-item-16'), findsNothing);
    expect(t.state<ScrollableState>(scroll).position.pixels, offset);
    await t.ensureVisible(key('work-load-more'));
    await t.tap(key('work-load-more'));
    await t.pumpAndSettle();
    expect(wire.visits.skip(1).map((u) => u.queryParameters['cursor']), [
      null,
      'before',
      null,
      'after',
      'new tail',
    ]);
    expect(
      wire.visits
          .skip(1)
          .every((u) => u.queryParameters['category'] == 'attention'),
      isTrue,
    );
  });

  testWidgets(
    'pull retries an initially unavailable list and detail; stale detail survives a poll',
    (t) async {
      final detail = fixture('work-item', 'pending');
      detail['work_item']['item']['issue_title'] = 'Last observed title';
      final wire = _Queue()
        ..replies.addAll([
          (_) => const FactoryResponse(503, []),
          (uri) => page(uri, [1]),
          (_) => const FactoryResponse(503, []),
          (_) => ok(detail),
          (_) => const FactoryResponse(503, []),
          (_) => const FactoryResponse(404, []),
        ]);
      await openWork(t, wire);
      expect(find.text('Work items unavailable'), findsOneWidget);
      expect(find.widgetWithText(FilledButton, 'Retry'), findsOneWidget);
      await t.drag(key('work-list'), const Offset(0, 450));
      await t.pumpAndSettle();
      await t.tap(key('work-item-1'));
      await t.pumpAndSettle();
      expect(find.text('Work item unavailable'), findsOneWidget);
      expect(find.widgetWithText(FilledButton, 'Retry'), findsOneWidget);
      await t.drag(find.byType(ListView), const Offset(0, 450));
      await t.pumpAndSettle();
      final stampFinder = find.byWidgetPredicate(
        (w) =>
            w is Tooltip &&
            (w.message ?? '').startsWith('Last successful read:'),
      );
      final stamp = t.widget<Tooltip>(stampFinder).message;
      await t.pump(const Duration(seconds: 31));
      await t.pumpAndSettle();
      expect(find.text('Stale · refresh failed'), findsOneWidget);
      expect(find.text('Last observed title'), findsOneWidget);
      expect(t.widget<Tooltip>(stampFinder).message, stamp);
      await t.tap(find.text('Retry'));
      await t.pumpAndSettle();
      expect(find.text('Work item no longer available'), findsOneWidget);
      expect(find.text('Last observed title'), findsNothing);
      await t.pump(const Duration(hours: 1));
      expect(
        wire.visits.skip(3).map((u) => u.path),
        List.filled(4, '/api/v1/factory/work-items/1'),
      );
    },
  );

  testWidgets(
    'work filters, rows and detail fields are readable at 200% in landscape',
    (t) async {
      await t.binding.setSurfaceSize(const Size(620, 280));
      addTearDown(() => t.binding.setSurfaceSize(null));
      final detail = fixture('work-item', 'pending');
      detail['work_item']['display_state'] = {'kind': 'waiting'};
      final wire = _Queue()
        ..replies.addAll([
          (uri) => page(uri, [1]),
          (_) => ok(detail),
        ]);
      final client = FactoryClient(transport: wire, now: t.binding.clock.now);
      addTearDown(client.close);
      await t.pumpWidget(
        MaterialApp(
          builder: (context, child) => MediaQuery(
            data: MediaQuery.of(
              context,
            ).copyWith(textScaler: TextScaler.linear(2)),
            child: child!,
          ),
          home: WorkListScreen(
            client: client,
            origin: Uri.https('controller.invalid'),
            category: 'all',
            onSignInRequired: () => fail('Unexpected 401'),
          ),
        ),
      );
      await t.pumpAndSettle();
      expect(
        find.bySemanticsLabel('Filter by team: All teams'),
        findsOneWidget,
      );
      final scroll = find
          .descendant(of: key('work-list'), matching: find.byType(Scrollable))
          .first;
      await t.scrollUntilVisible(
        key('work-item-1').hitTestable(),
        100,
        scrollable: scroll,
      );
      expect(find.semantics.byLabel(RegExp('State: In progress')), findsOne);
      await t.tap(key('work-item-1'));
      await t.pumpAndSettle();
      await t.scrollUntilVisible(
        find.widgetWithText(StatusChip, 'Waiting').hitTestable(),
        100,
      );
      expect(find.semantics.byLabel(RegExp('State: Waiting')), findsOne);
      expect(t.takeException(), isNull);
    },
  );

  testWidgets('a removed team is distinct from an unavailable work list', (
    t,
  ) async {
    var teamDiscoveries = 0;
    final wire = _Queue()
      ..workCampaigns = ((uri) => uri.queryParameters['team_id'] == '2' && ++teamDiscoveries == 2
          ? const FactoryResponse(404, [])
          : liveCampaigns())
      ..replies.addAll([
        (uri) => page(uri, [1]),
        (_) => roster(),
        (uri) => page(uri, [2]),
        (_) => roster(),
        (uri) => page(uri, [3]),
      ]);
    await openWork(t, wire);
    await t.tap(key('work-team'));
    await t.pumpAndSettle();
    await t.tap(key('team-2'));
    await t.pumpAndSettle();
    expect(find.text('Item 2'), findsOneWidget);
    await refreshVisible(t);
    expect(find.text('No team with that ID'), findsOneWidget);
    expect(find.text('Item 2'), findsNothing);
    expect(find.text('Work items unavailable'), findsNothing);
    await t.tap(key('work-team'));
    await t.pumpAndSettle();
    await t.tap(key('team-all'));
    await t.pumpAndSettle();
    expect(find.text('Item 3'), findsOneWidget);
    expect(wire.visits.last.queryParameters.containsKey('team_id'), isFalse);
    expect(wire.visits.where((u) => u.path.endsWith('/summary')), isEmpty);
  });

  testWidgets('a category read finishing under Teams stays in Work', (t) async {
    final pending = Completer<FactoryResponse>();
    final wire = _Queue()
      ..replies.addAll([
        (uri) => page(uri, [1]),
        (_) => pending.future,
        (_) => roster(),
      ]);
    await openWork(t, wire);
    await t.tap(key('work-category'));
    await t.pumpAndSettle();
    await t.tap(key('work-category-review'));
    await t.pump();
    await t.pump(const Duration(milliseconds: 400));
    final request = wire.visits.last;
    expect(request.queryParameters['category'], 'review');
    await t.tap(key('nav-teams'));
    await t.pump();
    pending.complete(page(request, [2]));
    await t.pumpAndSettle();
    expect(find.text('Second team'), findsOneWidget);
    expect(find.text('Item 2'), findsNothing);
    final reads = wire.visits.length;
    await t.tap(key('nav-work'));
    await t.pumpAndSettle();
    expect(
      find.descendant(
        of: key('work-category'),
        matching: find.text('In review'),
      ),
      findsOneWidget,
    );
    expect(find.text('Item 2'), findsOneWidget);
    expect(find.text('Item 1'), findsNothing);
    expect(wire.visits.length, reads);
  });

  for (final refused in ['roster', 'summary']) {
    testWidgets(
      '401 on $refused returns to sign-in required, not the cached Overview',
      (t) async {
        final wire = _Queue()
          ..replies.addAll([
            (_) => ok(fixture('overview', 'normal')),
            (_) =>
                refused == 'roster' ? const FactoryResponse(401, []) : roster(),
            if (refused == 'summary') (_) => const FactoryResponse(401, []),
          ]);
        await t.pumpWidget(SynthMobile(client: FactoryClient(transport: wire)));
        await t.pumpAndSettle();
        await t.tap(key('nav-teams'));
        await t.pumpAndSettle();
        if (refused == 'summary') {
          await t.tap(key('team-2'));
          await t.pumpAndSettle();
        }
        expect(find.text('Sign-in required'), findsOneWidget);
        expect(key('tile-total'), findsNothing);
        await t.tap(key('nav-teams'));
        await t.pumpAndSettle();
        expect(find.text('Sign-in required'), findsOneWidget);
        expect(wire.visits.length, refused == 'summary' ? 3 : 2);
      },
    );
  }

  for (final from in ['list', 'detail', 'popped detail']) {
    testWidgets('401 from $from clears every observation route', (t) async {
      final slow = Completer<FactoryResponse>();
      final wire = _Queue()
        ..replies.addAll([
          (uri) =>
              from == 'list' ? const FactoryResponse(401, []) : page(uri, [1]),
          (_) => from == 'popped detail'
              ? slow.future
              : const FactoryResponse(401, []),
        ]);
      await openWork(t, wire);
      if (from != 'list') {
        await t.tap(key('work-item-1'));
        await t.pump();
        await t.pump(const Duration(milliseconds: 400));
        if (from == 'popped detail') {
          await t.binding.handlePopRoute();
          await t.pumpAndSettle();
          expect(find.text('Item 1'), findsOneWidget);
          slow.complete(const FactoryResponse(401, []));
        }
      }
      await t.pumpAndSettle();
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(key('tile-total'), findsNothing);
      expect(find.text('Item 1', skipOffstage: false), findsNothing);
      expect(find.byType(BackButton), findsNothing);
      await expectRefreshDisabled(t);
      final n = wire.visits.length;
      await t.pump(const Duration(hours: 2));
      expect(wire.visits.length, n);
    });
  }
}
