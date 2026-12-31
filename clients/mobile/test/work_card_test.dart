import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/read_components.dart';
import 'package:synth_mobile/work_screens.dart';

import 'factory_fixture.dart';
import 'work_scope_fixture.dart';

class _Wire implements FactoryTransport {
  _Wire(this.reply);
  final FutureOr<FactoryResponse> Function(Uri) reply;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async =>
      uri.path.endsWith('/campaigns') ? liveCampaigns() : reply(uri);

  @override
  void close() {}
}

Future<void> mount(
  WidgetTester t,
  FutureOr<FactoryResponse> Function(Uri) reply, {
  String category = 'all',
  int? teamId,
  int? campaignId,
}) async {
  final client = FactoryClient(
    transport: _Wire(reply),
    now: t.binding.clock.now,
  );
  addTearDown(client.close);
  await t.pumpWidget(
    MaterialApp(
      theme: blueHourTheme(Brightness.light),
      home: WorkListScreen(
        client: client,
        origin: Uri.https('controller.invalid'),
        category: category,
        teamId: teamId,
        campaignId: campaignId,
        onSignInRequired: () => fail('Unexpected 401'),
      ),
    ),
  );
  await t.pumpAndSettle();
}

void main() {
  testWidgets('Work announces the issue once, then the state and reason before its owner', (t) async {
    await t.binding.setSurfaceSize(const Size(320, 960));
    addTearDown(() => t.binding.setSurfaceSize(null));
    t.platformDispatcher.textScaleFactorTestValue = 2;
    addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
    final list = fixture('work-items', 'first_page');
    final row = list['items'][0] as Map<String, dynamic>;
    row['item']['issue_title'] = 'Release checklist';
    row['display_state'] = {'kind': 'waiting'};
    row['category'] = 'waiting';
    row['waiting'] = {'summary': 'The host is low on memory. New work waits.'};
    row['owner'] = null;
    list.addAll({'items': [row], 'total': 1, 'has_more': false, 'next_cursor': null});
    await mount(t, (_) => ok(list));

    final labels = t.semantics.simulatedAccessibilityTraversal()
        .map((node) => node.getSemanticsData().label).join('\n');
    expect(RegExp(r'fixture/paused').allMatches(labels), hasLength(1));
    expect(RegExp('#132').allMatches(labels), hasLength(1));
    expect(
      labels,
      matches(RegExp(
        'Repository: fixture/paused.*Open issue #132 on GitHub.*Release checklist'
        '.*State: Waiting.*The host is low on memory\\. New work waits\\..*Owner: Not reported',
        dotAll: true,
      )),
    );
    expect(find.text('The host is low on memory. New work waits.'), findsOneWidget);
    expect(t.takeException(), isNull);
  });

  testWidgets('Work shows the approved-path refusal and recovery action', (t) async {
    const reason = 'The PR base SHA could not be read. The controller will recheck on its next poll.';
    final list = fixture('work-items', 'first_page');
    final row = list['items'][0] as Map<String, dynamic>;
    row['item']['dispatch_status'] = 'ready_for_review';
    row['category'] = 'review';
    row['waiting'] = {
      'actor': 'controller',
      'reason_code': 'initial_paths_base_unreadable',
      'summary': reason,
    };
    list.addAll({'items': [row], 'total': 1, 'has_more': false, 'next_cursor': null});
    await mount(t, (_) => ok(list));

    expect(find.text(reason), findsOneWidget);
    final labels = t.semantics.simulatedAccessibilityTraversal()
        .map((node) => node.getSemanticsData().label).join('\n');
    expect(labels, contains(reason));
  });

  testWidgets('Work shows the assigned slot name on the card and in detail', (t) async {
    final page = fixture('work-items', 'first_page');
    final row = page['items'][0];
    // WorkProjection.owner.name is the assigned slot's display_name.
    row['owner']['name'] = 'Night shift reviewer';
    await mount(t, (uri) => uri.path.endsWith('/work-items')
        ? ok(page)
        : ok(fixture('work-item', 'pending')..['work_item'] = row));
    expect(find.text('Owner: Night shift reviewer'), findsOneWidget);
    await t.tap(find.byKey(const ValueKey('work-item-132')));
    await t.pumpAndSettle();
    final value = find.text('Night shift reviewer');
    await t.scrollUntilVisible(value, 150);
    await t.pumpAndSettle();
    expect(value.hitTestable(), findsOneWidget);
    expect(find.semantics.byLabel(RegExp('Owner: Night shift reviewer')), findsOne);
  });

  testWidgets(
    'Work names every dispatch state and prefers the reported disposition',
    (t) async {
      await t.binding.setSurfaceSize(const Size(390, 844));
      addTearDown(() => t.binding.setSurfaceSize(null));
      t.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
      const cases = [
        ('pending', 'queued', null, 'Queued'),
        ('dispatched', 'active', null, 'In progress'),
        ('verifying', 'active', null, 'In progress'),
        ('awaiting_human_review', 'review', null, 'Needs review'),
        ('ready_for_review', 'review', null, 'Needs review'),
        ('escalated', 'attention', null, 'Needs attention'),
        ('failed', 'attention', null, 'Needs attention'),
        ('cancelled', 'finished', null, 'Finished'),
        ('completed', 'finished', null, 'Finished'),
        ('merged', 'finished', null, 'Merged'),
        ('escalated', 'split', {'kind': 'split'}, 'Split'),
        (
          'escalated',
          'split',
          {'kind': 'split', 'total_count': 2, 'merged_count': 1},
          'Split into 2 parts · 1 merged',
        ),
        ('pending', 'waiting', {'kind': 'waiting'}, 'Waiting'),
        (
          'pending',
          'waiting',
          {'kind': 'waiting', 'dependency_issue_number': 42},
          'Waiting for #42',
        ),
        ('future_status', 'unknown', null, 'Unknown state'),
        ('pending', 'unknown', {'kind': 'future_disposition'}, 'Unknown state'),
      ];
      final listing = fixture('work-items', 'first_page');
      final template = listing['items'][0] as Map<String, dynamic>;
      final rows = [
        for (final (index, c) in cases.indexed)
          {
            ...template,
            'category': c.$2,
            'display_state': c.$3,
            'item': {
              ...template['item'] as Map,
              'id': index + 1,
              'dispatch_status': c.$1,
            },
          },
      ];
      listing.addAll({
        'items': rows,
        'total': rows.length,
        'has_more': false,
        'next_cursor': null,
      });
      await mount(
        t,
        (uri) => uri.path.endsWith('/work-items')
            ? ok(listing)
            : ok(fixture('work-item', 'pending')..['work_item'] = rows.last),
      );

      final scroll = find.descendant(
        of: find.byKey(const ValueKey('work-list')),
        matching: find.byType(Scrollable),
      );
      for (final (index, c) in cases.indexed) {
        final row = find.byKey(ValueKey('work-item-${index + 1}'));
        await t.scrollUntilVisible(row.hitTestable(), 100, scrollable: scroll);
        expect(
          find.descendant(
            of: row,
            matching: find.widgetWithText(StatusChip, c.$4),
          ),
          findsOneWidget,
        );
        final secondary = find.descendant(
          of: row,
          matching: find.textContaining('Reported state:'),
        );
        if (c.$4 == 'Unknown state') {
          final code = c.$3?['kind'] ?? c.$1;
          expect(t.widget<Text>(secondary).data, 'Reported state: $code');
        } else {
          expect(secondary, findsNothing);
        }
      }
      await t.tap(find.byKey(ValueKey('work-item-${rows.length}')));
      await t.pumpAndSettle();
      expect(find.widgetWithText(StatusChip, 'Unknown state'), findsOneWidget);
      expect(find.text('Reported state: future_disposition'), findsOneWidget);
      expect(find.textContaining('pending'), findsNothing);
    },
  );

  testWidgets(
    'Only a first read shows silhouettes; a failed refresh keeps the cards',
    (t) async {
      final first = Completer<FactoryResponse>();
      final refresh = Completer<FactoryResponse>();
      var reads = 0;
      await mount(t, (_) => (++reads == 1 ? first : refresh).future);
      expect(find.semantics.byLabel('Reading work items'), findsOne);
      expect(find.byKey(const ValueKey('work-count')), findsNothing);
      first.complete(ok(fixture('work-items', 'first_page')));
      await t.pumpAndSettle();
      final observed = find.text('Fixture issue 132');
      expect(observed, findsOneWidget);
      await t.pump(const Duration(seconds: 31));
      await t.pump();
      expect(reads, 2);
      expect(observed, findsOneWidget);
      expect(find.byType(ReadSkeleton), findsNothing);
      refresh.complete(const FactoryResponse(503, []));
      await t.pumpAndSettle();
      expect(observed, findsOneWidget);
      expect(find.text('Stale · refresh failed'), findsOneWidget);
      expect(find.text('Retry'), findsOneWidget);
    },
  );

  testWidgets('a campaign link on an older controller labels its actual rows all time', (t) async {
    await mount(
      t,
      (uri) {
        expect(uri.queryParameters, {'category': 'all', 'campaign_id': '57'});
        return ok(fixture('work-items', 'first_page'));
      },
      campaignId: 57,
    );
    expect(find.text('132 items, all time'), findsOneWidget);
    expect(find.text('Fixture issue 132'), findsOneWidget);
    expect(find.byKey(const ValueKey('work-scope')), findsNothing);
  });

  testWidgets(
    'Clear filters resets both filters; a truly empty list offers Refresh',
    (t) async {
      final requests = <Uri>[];
      await mount(
        t,
        (uri) {
          requests.add(uri);
          final empty = fixture('work-items', 'empty');
          empty['filters']['category'] = uri.queryParameters['category'];
          empty['filters']['team_id'] = int.tryParse(
            uri.queryParameters['team_id'] ?? '',
          );
          return ok(empty);
        },
        category: 'review',
        teamId: 2,
      );
      expect(find.text('No matching work items'), findsOneWidget);
      expect(requests.single.queryParameters, {
        'category': 'review',
        'team_id': '2',
      });
      await t.tap(find.text('Clear filters'));
      await t.pumpAndSettle();
      expect(requests.last.queryParameters, {'category': 'all'});
      expect(find.text('No work items'), findsOneWidget);
      expect(find.text('Clear filters'), findsNothing);
      await t.tap(find.text('Refresh'));
      await t.pumpAndSettle();
      expect(requests.length, 3);
      expect(requests.last, requests[1]);
    },
  );

  testWidgets(
    'An empty cached result cannot clear its selection to bypass backoff',
    (t) async {
      final requests = <Uri>[];
      await mount(t, (uri) {
        requests.add(uri);
        if (requests.length == 2) {
          return const FactoryResponse(429, [], retryAfter: '90');
        }
        return ok(fixture('work-items', 'empty'));
      }, category: 'review');
      expect(find.text('Clear filters'), findsOneWidget);
      await t.pump(const Duration(seconds: 31));
      await t.pumpAndSettle();
      expect(find.textContaining('Stale · refresh paused'), findsOneWidget);
      final retry = find.widgetWithText(TextButton, 'Retry');
      expect(t.widget<TextButton>(retry).onPressed, isNull);
      await t.tap(retry);
      expect(find.text('Clear filters'), findsNothing);
      final category = find.byKey(const ValueKey('work-category'));
      expect(t.widget<FilterChip>(category).onSelected, isNull);
      expect(
        find.descendant(of: category, matching: find.text('In review')),
        findsOneWidget,
      );
      await t.pump(const Duration(seconds: 89));
      expect(requests.length, 2);
      await t.pump(const Duration(seconds: 2));
      await t.pumpAndSettle();
      expect(requests.length, 3);
      expect(requests.last, requests.first);
      expect(find.text('Clear filters'), findsOneWidget);
    },
  );
}
