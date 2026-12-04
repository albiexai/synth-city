import 'dart:async';
import 'dart:collection';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

// Keep the wire shape in the versioned contract, vary only the observations
// and timing needed to exercise navigation failures across real routes.
Map<String, dynamic> fixture(String file, String scenario) =>
    jsonDecode(
          File(
            '../../backend/tests/factory/fixtures/v1-p04/$file.json',
          ).readAsStringSync(),
        )[scenario]['response']
        as Map<String, dynamic>;

FactoryResponse ok(Map<String, dynamic> value) =>
    FactoryResponse(200, utf8.encode(jsonEncode(value)));

final class _Queue implements FactoryTransport {
  final replies = Queue<FutureOr<FactoryResponse> Function(Uri)>();
  final visits = <Uri>[];
  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) async {
    visits.add(uri);
    return replies.removeFirst()(uri);
  }

  @override
  void close() {}
}

FactoryResponse page(Uri uri, List<int> ids, {String? next, int? total}) {
  final value = fixture('work-items', 'first_page');
  final template = value['items'][0] as Map<String, dynamic>;
  final team = int.tryParse(uri.queryParameters['team_id'] ?? '') ?? 1;
  final category = uri.queryParameters['category'] ?? 'all';
  value['filters']['category'] = category;
  value['filters']['team_id'] = int.tryParse(
    uri.queryParameters['team_id'] ?? '',
  );
  value['items'] = [
    for (final id in ids)
      {
        ...template,
        'category': category == 'all' ? 'active' : category,
        'item': {
          ...template['item'] as Map,
          'id': id,
          'issue_number': id + 1000,
          'issue_title': 'Item $id',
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
}) async {
  wire.replies.addFirst((_) => ok(fixture('overview', 'normal')));
  await t.pumpWidget(SynthMobile(client: FactoryClient(transport: wire)));
  await t.pumpAndSettle();
  await t.tap(
    category == 'all' ? find.text('Work items · 132') : key('count-$category'),
  );
  await t.pumpAndSettle();
  expect(wire.visits[1].queryParameters['category'] ?? 'all', category);
}

void main() {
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
        key('work-load-more'),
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
      await t.pageBack();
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
    await t.tap(key('work-load-more'));
    await t.pumpAndSettle();
    expect(key('work-item-1'), findsOneWidget);
    expect(key('work-item-2'), findsOneWidget);
    expect(wire.visits[2], wire.visits[3]);
    expect(wire.visits[3].queryParameters['cursor'], 'a/b?c');
  });

  testWidgets(
    'changing teams resets the cursor; late old-team page cannot append',
    (t) async {
      final slow = Completer<FactoryResponse>();
      final wire = _Queue()
        ..replies.addAll([
          (uri) => page(uri, [1], next: 'old-page', total: 2),
          (_) => slow.future,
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
      await t.tap(key('team-2'));
      await t.pumpAndSettle();
      expect(wire.visits.last.queryParameters['team_id'], '2');
      expect(wire.visits.last.queryParameters.containsKey('cursor'), isFalse);
      expect(find.text('Item 42'), findsOneWidget);
      expect(find.text('Second team'), findsOneWidget);
      expect(wire.visits.where((u) => u.path.endsWith('/summary')), isEmpty);
      slow.complete(page(oldRequest, [99]));
      await t.pumpAndSettle();
      expect(find.text('Item 99'), findsNothing);
      expect(find.text('Item 1'), findsNothing);
      expect(find.text('Item 42'), findsOneWidget);
    },
  );

  testWidgets('a removed team is distinct from an unavailable work list', (
    t,
  ) async {
    final wire = _Queue()
      ..replies.addAll([
        (uri) => page(uri, [1]),
        (_) => roster(),
        (uri) => page(uri, [2]),
        (_) => const FactoryResponse(404, []),
        (_) => roster(),
        (uri) => page(uri, [3]),
      ]);
    await openWork(t, wire);
    await t.tap(key('work-team'));
    await t.pumpAndSettle();
    await t.tap(key('team-2'));
    await t.pumpAndSettle();
    expect(find.text('Item 2'), findsOneWidget);
    await t.tap(key('work-refresh'));
    await t.pumpAndSettle();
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
        await t.tap(find.byTooltip('Teams'));
        await t.pumpAndSettle();
        if (refused == 'summary') {
          await t.tap(key('team-2'));
          await t.pumpAndSettle();
        }
        expect(find.text('Sign-in required'), findsOneWidget);
        expect(find.text('Work items · 132'), findsNothing);
        expect(
          t
              .widget<IconButton>(
                find.widgetWithIcon(IconButton, Icons.groups_outlined),
              )
              .onPressed,
          isNull,
        );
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
      expect(find.text('Work items · 132'), findsNothing);
      expect(find.text('Item 1'), findsNothing);
      expect(find.byType(BackButton), findsNothing);
      expect(
        t
            .widget<IconButton>(find.widgetWithIcon(IconButton, Icons.refresh))
            .onPressed,
        isNull,
      );
      final n = wire.visits.length;
      await t.pump(const Duration(hours: 2));
      expect(wire.visits.length, n);
    });
  }
}
