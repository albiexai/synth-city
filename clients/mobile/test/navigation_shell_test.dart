import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/brand.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

import 'factory_fixture.dart';
import 'overflow_actions.dart';
import 'overview_campaign_fixture.dart';
import 'recent_history_fixture.dart';

const _overview = '/api/v1/factory/overview';
const _work = '/api/v1/factory/work-items';
const _teams = '/api/v1/agent-teams/presets';
const _campaigns = '/api/v1/factory/campaigns';

final class _Wire implements FactoryTransport {
  final visits = <Uri>[];
  FutureOr<FactoryResponse>? Function(Uri)? intercept;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path == '/api/v1/status' || uri.path == '/health') {
      return const FactoryResponse(404, []);
    }
    if (uri.path == '/api/v1/auth/status') {
      return ok({
        'instance_id': '6033ba6a-cc31-4153-bfff-7dd22a7802ee',
        'signin_enabled': false,
        'device_flow_enabled': false,
      });
    }
    visits.add(uri);
    final replacement = intercept?.call(uri);
    if (replacement != null) return replacement;
    switch (uri.path) {
      case _overview:
        return ok(fixture('overview', 'normal'));
      case _teams:
        return ok({
          'presets': [
            {'id': 1, 'name': 'Roster at ${uri.authority}'},
          ],
        });
      case '$_teams/1/summary':
        return ok({'preset_id': 1, 'supervisor_observation': null});
      case '/api/v1/supervisor-sessions':
        return FactoryResponse(200, utf8.encode('[]'));
      case _work:
        final data = fixture('work-items', 'first_page');
        final category = uri.queryParameters['category']!;
        final row = data['items'][0] as Map<String, dynamic>;
        return ok({
          ...data,
          'filters': {'category': category, 'team_id': null},
          'total': 24,
          'next_cursor': null,
          'has_more': false,
          'items': [
            for (var id = 1; id <= 24; id++)
              {
                ...row,
                'category': category == 'all' ? 'active' : category,
                'item': {
                  ...row['item'] as Map,
                  'id': id,
                  'issue_title': 'Item $id',
                },
              },
          ],
        });
      case '$_work/12':
        final detail = fixture('work-item', 'pending');
        detail['work_item']['item']['id'] = 12;
        detail['work_item']['item']['issue_title'] = 'Detail twelve';
        return ok(detail);
      case _campaigns:
        return _campaignPage();
      default:
        throw StateError('Unexpected read: $uri');
    }
  }

  @override
  void close() {}
}

FactoryResponse _campaignPage({int finished = 0}) => ok({
  'schema_version': 1,
  'generated_at': '2026-01-01T10:00:00Z',
  'total': 0,
  'counts': {'live': 0, 'finished': finished},
  'campaigns': [],
  'next_cursor': null,
  'has_more': false,
});

Finder _key(String value) => find.byKey(ValueKey(value));

Future<void> _open(WidgetTester t, _Wire wire) async {
  t.view.devicePixelRatio = 1;
  t.view.physicalSize = const Size(390, 844);
  addTearDown(t.view.reset);
  await t.pumpWidget(
    SynthMobile(
      client: FactoryClient(transport: wire, now: t.binding.clock.now),
    ),
  );
  await t.pumpAndSettle();
}

Future<void> _tab(WidgetTester t, String label) async {
  await t.tap(_key('nav-$label'));
  await t.pumpAndSettle();
}

Future<void> _back(WidgetTester t) async {
  await t.binding.handlePopRoute();
  await t.pumpAndSettle();
}

void main() {
  setUp(mockRecentControllerHistory);
  testWidgets('Work tiles open the scope displayed on Overview', (t) async {
    final wire = _Wire();
    wire.intercept = (uri) {
      if (uri.path == _campaigns) {
        return liveCampaignPage([liveCampaignRow(11, 1)]);
      }
      if (uri.path == '$_teams/1/summary') {
        return ok({'preset_id': 1, 'campaign': teamCampaign()});
      }
      if (uri.path == _work && uri.queryParameters['campaign_id'] == '11') {
        if (uri.queryParameters['category'] == 'finished') {
          return ok({
            ...campaignWorkPage(11),
            'filters': {'category': 'finished', 'campaign_id': 11},
            'items': [fixture('work-items', 'first_page')['items'][1]],
            'total': 1,
            'has_more': false,
            'next_cursor': null,
          });
        }
        return ok(campaignWorkPage(11));
      }
      return null;
    };
    await _open(t, wire);
    Future<void> tap(Finder target) async {
      await t.ensureVisible(target);
      await t.tap(target);
      await t.pumpAndSettle();
    }

    Uri lastWork() => wire.visits.lastWhere((uri) => uri.path == _work);
    for (final (tile, category) in [('total', 'all'), ('finished', 'finished')]) {
      await tap(_key('tile-$tile'));
      expect(lastWork().queryParameters, {
        'category': category, 'campaign_id': '11',
      });
      expect(find.text('This campaign'), findsOneWidget);
      await _back(t);
    }
    await tap(find.text('All time'));
    await tap(_key('tile-total'));
    expect(lastWork().queryParameters, {'category': 'all'});
    expect(find.text('All time'), findsOneWidget);
  });

  testWidgets('a reminder opens its exact item, Back restores Overview, and 401 purges both', (t) async {
    final wire = _Wire();
    var deny = false;
    wire.intercept = (uri) {
      if (uri.path == _overview) {
        return ok({
          ...fixture('overview', 'normal'),
          'generated_at': t.binding.clock.now().toUtc().toIso8601String(),
          'reminder_attention': [
            {'kind': 'workspace_release', 'scope_id': 91, 'issue_number': 48,
             'work_item_id': 12, 'reminder_count': 3, 'reminder_cap': 3},
          ],
        });
      }
      if (deny && uri.path == '$_work/12') return const FactoryResponse(401, []);
      return null;
    };
    await _open(t, wire);
    final reason = find.text('Workspace release overdue · #48');
    final traversal = t.semantics.simulatedAccessibilityTraversal()
        .map((node) => node.getSemanticsData().label).join('\n');
    expect(traversal, matches(RegExp(
      'Observed just now.*Needs you.*Needs attention.*Why it needs you.*Workspace release overdue',
      dotAll: true,
    )));
    final tap = find.ancestor(of: reason, matching: find.byType(TextButton));
    await t.ensureVisible(reason);
    expect(t.getSize(tap).shortestSide, greaterThanOrEqualTo(48));
    await t.tap(tap);
    await t.pumpAndSettle();
    expect(find.text('Detail twelve'), findsOneWidget);
    expect(wire.visits.map((u) => u.path), [_overview, _campaigns, '$_work/12']);
    await _back(t);
    expect(reason, findsOneWidget);
    expect(find.text('Detail twelve'), findsNothing);
    deny = true;
    await t.tap(reason);
    await t.pumpAndSettle();
    expect(find.text('Sign-in required'), findsOneWidget);
    expect(reason, findsNothing);
    expect(find.text('Detail twelve'), findsNothing);
    expect(wire.visits.map((u) => u.path), [_overview, _campaigns, '$_work/12', '$_work/12']);
  });

  testWidgets('Refresh moves to overflow when identity needs the width', (
    t,
  ) async {
    final wire = _Wire();
    await _open(t, wire);
    final refresh = _key('overview-refresh');
    expect(t.getSize(refresh).shortestSide, greaterThanOrEqualTo(48));
    expect(find.text('Refresh'), findsOneWidget);
    await t.tap(refresh);
    await t.pumpAndSettle();
    expect(wire.visits.map((u) => u.path), [
      _overview,
      _campaigns,
      _overview,
      _campaigns,
    ]);
    await t.tap(find.byTooltip('More options'));
    await t.pumpAndSettle();
    expect(find.text('About'), findsOneWidget);
    expect(find.text('Refresh'), findsOneWidget); // Not duplicated in the menu.
    await _back(t);
    t.platformDispatcher.textScaleFactorTestValue = 2;
    addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
    await t.pumpAndSettle();
    expect(find.text('Refresh'), findsNothing);
    await refreshVisible(t);
    expect(wire.visits.map((u) => u.path), [
      _overview,
      _campaigns,
      _overview,
      _campaigns,
      _overview,
      _campaigns,
    ]);
  });

  testWidgets('drill-down and both detail stacks retain filter and position', (
    t,
  ) async {
    final wire = _Wire();
    await _open(t, wire);
    final tile = _key('tile-attention');
    await t.ensureVisible(tile);
    await t.tap(tile);
    await t.pumpAndSettle();
    expect(find.byType(BackButton), findsNothing);
    expect(wire.visits.last.queryParameters['category'], 'attention');

    final scroll = find.descendant(
      of: _key('work-list'),
      matching: find.byType(Scrollable),
    );
    final row = _key('work-item-12');
    await t.scrollUntilVisible(row.hitTestable(), 350, scrollable: scroll);
    final position = t.state<ScrollableState>(scroll).position.pixels;
    expect(position, greaterThan(0));
    await t.tap(row);
    await t.pumpAndSettle();
    expect(find.byType(BackButton), findsOneWidget);
    await _tab(t, 'teams');
    expect(find.byType(BackButton), findsNothing);
    await t.tap(_key('team-1'));
    await t.pumpAndSettle();
    await _tab(t, 'work');
    expect(find.text('Detail twelve'), findsOneWidget);
    await _back(t);
    expect(t.state<ScrollableState>(scroll).position.pixels, position);
    expect(row.hitTestable(), findsOneWidget);
    await _back(t);
    expect(tile, findsOneWidget);
    await _tab(t, 'teams');
    expect(_key('team-detail'), findsOneWidget);
    await _back(t);
    expect(_key('team-1'), findsOneWidget);
    await _tab(t, 'campaigns');
    expect(find.byType(BackButton), findsNothing);
    await _back(t);
    expect(tile, findsOneWidget);
    expect(wire.visits.map((u) => u.path), [
      _overview,
      _campaigns, // Overview headline discovery
      _campaigns, // Work scope discovery
      _work,
      '$_work/12',
      _teams,
      '$_teams/1/summary',
      '/api/v1/supervisor-sessions',
      _campaigns, // initial Campaigns tab read
    ]);
  });

  testWidgets(
    'picker back cancels without mutating Work or the Teams destination',
    (t) async {
      final wire = _Wire();
      await _open(t, wire);
      await _tab(t, 'work');
      await t.tap(_key('work-team'));
      await t.pumpAndSettle();
      await _tab(t, 'teams');
      expect(find.text('Filter by team'), findsNothing);
      await _tab(t, 'work');
      expect(find.text('Filter by team'), findsOneWidget);
      await _back(t);
      expect(find.text('All teams'), findsOneWidget);
      expect(wire.visits.map((u) => u.path), [
        _overview,
        _campaigns,
        _campaigns,
        _work,
        _teams,
        _teams,
      ]);
      await _back(t);
      expect(_key('tile-total'), findsOneWidget);
    },
  );

  testWidgets('overflow, About and Factories pause the previous tab', (
    t,
  ) async {
    final wire = _Wire();
    await _open(t, wire);
    await _tab(t, 'teams');
    await t.tap(find.byTooltip('More options'));
    await t.pumpAndSettle();
    await t.pump(const Duration(minutes: 2));
    await t.tap(find.text('About'));
    await t.pumpAndSettle();
    expect(find.byType(AboutScreen), findsOneWidget);
    await t.pump(const Duration(minutes: 2));
    expect(wire.visits.map((u) => u.path), [_overview, _campaigns, _teams]);
    await _back(t);
    expect(wire.visits.map((u) => u.path), [
      _overview,
      _campaigns,
      _teams,
      _teams,
    ]);
    await chooseOverflow(t, 'Factories');
    await t.pumpAndSettle();
    await t.tap(find.byTooltip('Add factory'));
    await t.pumpAndSettle();
    await t.pump(const Duration(minutes: 2));
    expect(wire.visits.length, 4);
    await t.enterText(find.byType(TextField), 'http://127.0.0.1:18766');
    await t.tap(find.text('Check address'));
    await t.pumpAndSettle();
    await t.tap(find.text('Add'));
    await t.pumpAndSettle();
    expect(wire.visits.last.port, 18766);
    expect(wire.visits.last.path, _campaigns);
    expect(find.text('Roster at 127.0.0.1:18765', skipOffstage: false), findsNothing);
    await _tab(t, 'teams');
    expect(find.text('Roster at 127.0.0.1:18766'), findsOneWidget);
    expect(wire.visits.length, 7);
  });

  testWidgets(
    'an interrupted live-to-finished campaign chain waits for its tab',
    (t) async {
      final wire = _Wire();
      final pending = Completer<FactoryResponse>();
      await _open(t, wire);
      wire.intercept = (uri) => uri.path == _campaigns && !pending.isCompleted
          ? pending.future
          : null;
      await t.tap(_key('nav-campaigns'));
      await t.pump();
      await t.pump();
      expect(wire.visits.last.path, _campaigns);
      await t.tap(_key('nav-teams'));
      await t.pump();
      pending.complete(_campaignPage(finished: 1));
      await t.pumpAndSettle();
      expect(wire.visits.map((u) => u.path), [
        _overview,
        _campaigns,
        _campaigns,
        _teams,
      ]);
      await _tab(t, 'campaigns');
      expect(find.text('No campaigns'), findsOneWidget);
      expect(wire.visits.last.queryParameters['status'], 'live');
      expect(wire.visits.length, 5);
    },
  );

  testWidgets(
    'busy and 429 disable refresh across tabs; hidden 401 revokes every tab',
    (t) async {
      final wire = _Wire();
      final pending = Completer<FactoryResponse>();
      var throttled = true;
      wire.intercept = (uri) {
        if (uri.path == _teams && throttled) {
          throttled = false;
          return const FactoryResponse(429, [], retryAfter: '60');
        }
        return null;
      };
      await _open(t, wire);
      await _tab(t, 'work');
      await _tab(t, 'teams');
      await _tab(t, 'overview');
      await expectRefreshDisabled(t);
      expect(wire.visits.length, 5);
      await t.pump(const Duration(seconds: 61));
      await t.pumpAndSettle();
      expect(wire.visits.last.path, _campaigns);
      wire.intercept = (uri) => uri.path == _campaigns ? pending.future : null;
      await t.tap(_key('nav-campaigns'));
      await t.pump();
      await t.pump();
      await expectRefreshDisabled(t);
      await t.tap(_key('nav-work'));
      await t.pump();
      pending.complete(const FactoryResponse(401, []));
      await t.pumpAndSettle();
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(find.text('Item 1', skipOffstage: false), findsNothing);
      expect(
        find.byKey(const ValueKey('tile-total'), skipOffstage: false),
        findsNothing,
      );
      expect(wire.visits.map((u) => u.path), [
        _overview,
        _campaigns,
        _campaigns,
        _work,
        _teams,
        _overview,
        _campaigns,
        _campaigns,
      ]);
      await t.tap(_key('nav-teams'));
      await t.pump(const Duration(minutes: 2));
      expect(find.text('Sign-in required'), findsOneWidget);
      expect(wire.visits.length, 8);
    },
  );

  testWidgets(
    'reduced motion presents the destination and About without transitional frames',
    (t) async {
      t.platformDispatcher.accessibilityFeaturesTestValue =
          FakeAccessibilityFeatures(disableAnimations: true);
      addTearDown(t.platformDispatcher.clearAccessibilityFeaturesTestValue);
      final wire = _Wire();
      await _open(t, wire);
      await t.tap(_key('nav-teams'));
      await t.pump();
      expect(_key('teams-roster'), findsOneWidget);
      expect(
        t.widget<NavigationBar>(find.byType(NavigationBar)).animationDuration,
        Duration.zero,
      );
      await t.pumpAndSettle();
      await chooseOverflow(t, 'About');
      final route = ModalRoute.of(t.element(find.byType(AboutScreen)))!;
      expect(route.transitionDuration, Duration.zero);
      expect(route.reverseTransitionDuration, Duration.zero);
      await _back(t);
      expect(_key('team-1'), findsOneWidget);
      expect(wire.visits.map((u) => u.path), [_overview, _campaigns, _teams]);
    },
  );
}
