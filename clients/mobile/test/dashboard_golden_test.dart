import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/main.dart';

import 'factory_fixture.dart';
import 'golden_fonts.dart';
import 'overflow_actions.dart';
import 'overview_campaign_fixture.dart';
import 'recent_history_fixture.dart';
import 'retrospective_fixture.dart';
import 'version_line.dart';

const _historyScreens = ['finished_campaign', 'retrospective', 'not_recorded'];

// Use fixed local wall times so timezone differences cannot move card dates.
final _now = DateTime(2026, 12, 4, 10, 15);

Map<String, Object?> _hostProblems() => hostReport(_now, {
  'current_levels': [
    {'source_key': '8:1', 'reason': 'free_space', 'level': 'critical'},
  ],
  'current_holds': {'restoring': false, 'held': [['8:1', 'free_space']]},
  'gaps': [
    {
      'id': 1,
      'kind': 'computer',
      'started_at': hostTime(DateTime(2026, 12, 3, 22, 5)),
      'ended_at': hostTime(DateTime(2026, 12, 4, 6, 30)),
    },
  ],
  'gap_teams': [{'gap_id': 1, 'preset_id': 7, 'needs_start': true}],
});

final class _Seed implements FactoryTransport {
  _Seed(this.screen);
  final String screen;
  Completer<FactoryResponse>? pending;
  bool hasWork = false;

  Map<String, dynamic> _workPage() {
    final page = fixture('work-items', 'first_page');
    for (final row in page['items'] as List) {
      row['owner']['slot_id'] = 42;
      row['owner']['name'] = 'Release coordinator';
    }
    return page;
  }

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    if (uri.path == '/health') {
      return ok({
        'version': switch (screen) {
          'controller_old' => tooOldVersion,
          'controller_new' => tooNewVersion,
          _ => supportedVersion,
        },
      });
    }
    if (uri.path.endsWith('/overview')) {
      if (screen == 'controller_old' || screen == 'controller_new') {
        return ok({'schema_version': 2});
      }
      if (screen == 'loading') {
        pending = Completer<FactoryResponse>();
        return pending!.future;
      }
      if (screen == 'unavailable') return const FactoryResponse(503, []);
      if (screen == 'forbidden') {
        return FactoryResponse(403, '{"detail":{"code":"admin_required"}}'.codeUnits);
      }
      if (screen == 'sign_in') return const FactoryResponse(401, []);
    }
    if (uri.path.endsWith('/work-items') && uri.queryParameters['limit'] == '1') {
      return ok(campaignWorkPage(7, selector: 'milestone:Sample release'));
    }
    if (screen == 'stale' && uri.path.endsWith('/work-items')) {
      if (hasWork) return const FactoryResponse(503, []);
      hasWork = true;
    }
    if (screen == 'overview_host') {
      if (uri.path == '/api/v1/auth/me') return ok({'role': 'admin'});
      if (uri.path == '/api/v1/agent-teams/presets') {
        return ok({'presets': [{'id': 7, 'name': 'Release crew'}]});
      }
      if (uri.path == '/api/v1/health/host') return hostReply(_hostProblems(), _now);
    }
    final stamp = _now.toUtc().toIso8601String();
    if (_historyScreens.contains(screen) && uri.path == '/api/v1/factory/campaigns') {
      final finished = uri.queryParameters['status'] == 'finished';
      return ok({
        'schema_version': 1, 'generated_at': stamp,
        'counts': {'live': 0, 'finished': 1}, 'total': finished ? 1 : 0,
        'has_more': false, 'next_cursor': null,
        'campaigns': [if (finished) {
          'id': 9, 'status': 'finished', 'selector': 'milestone:Winter release',
          'team': {'id': 1, 'name': 'Release crew'},
          'started_at': _now.subtract(const Duration(days: 6)).toUtc().toIso8601String(),
          'finished_at': stamp,
          'source': screen == 'not_recorded' ? null : {'kind': 'frozen', 'as_of': stamp},
          'in_scope': {'value': screen == 'not_recorded' ? null : 6},
          'merged': {'value': screen == 'not_recorded' ? null : 6},
        }],
      });
    }
    if (uri.path.startsWith('/api/v1/supervisor-sessions')) {
      final waiting = {'reason': 'question', 'since': stamp};
      final body = uri.path.endsWith('/7')
          ? {..._console, 'waiting_input': waiting}
          : [_console];
      return FactoryResponse(200, utf8.encode(jsonEncode(body)));
    }
    final snapshot = switch (uri.path) {
      '/api/v1/factory/campaigns/9/health' => finalHealth(stamp, recorded: screen != 'not_recorded'),
      '/api/v1/agent-teams/campaigns/9/pace-summary' => storedPace(stamp, recorded: screen != 'not_recorded'),
      '/api/v1/status' => {
        'instance': {'name_configured': true, 'name': 'Atlas Factory'},
      },
      '/api/v1/factory/overview' => {
        ...fixture('overview', 'normal'),
        'reminder_attention': [
          {'kind': 'workspace_release', 'scope_id': 8, 'work_item_id': 132,
           'issue_number': 132, 'reminder_count': 3, 'reminder_cap': 3},
        ],
      },
      '/api/v1/factory/work-items' => {
        ..._workPage(),
        if (uri.queryParameters['campaign_id'] == '7') ...{
          'total': 2,
          'has_more': false,
          'next_cursor': null,
          'campaign': {
            'id': 7,
            'selector': 'milestone:Sample release',
            'in_scope': 63,
            'done': 34,
          },
        },
      },
      '/api/v1/factory/work-items/132' => {
        'schema_version': 1,
        'work_item': _workPage()['items'][0],
      },
      '/api/v1/agent-teams/presets' => {
        'presets': [
          {
            'id': 1,
            'name': 'Release crew',
            'description': 'Coordinates the next release.',
            'autonomy_enabled': true,
            'dispatch_paused': false,
            'slots': [{}, {}],
          },
          {
            'id': 2,
            'name': 'Quiet team',
            'description': 'Maintains archived work.',
            'autonomy_enabled': false,
            'dispatch_paused': true,
            'slots': [],
          },
        ],
      },
      '/api/v1/agent-teams/presets/1/summary' => {
        'preset_id': 1,
        'checked_at': stamp,
        'valid_until': _now.add(const Duration(minutes: 5)).toUtc().toIso8601String(),
        'coverage_complete': true,
        'coverage_reason': [],
        'next_actor_coverage_complete': true,
        'next_actors': ['operator'],
        'waiting_input': [],
        'attention': [],
        'required_ci_unreadable': [],
        'hold_code': null,
        'human_actions': [
          {'scope_id': 8, 'issue_number': 132, 'work_item_id': 132, 'kind': 'review_pr',
           'state': 'requested', 'assessment_current': true, 'source': 'dispatch'},
        ],
        'campaign': {
          'campaign_status': 'active',
          'done_count': 34,
          'in_scope_count': 63,
          'closed_without_delivery_count': 2,
        },
        'supervisor_observation': {
          'actor_id': 3,
          'address': {'actor_id': 3, 'display_name': 'Release Supervisor'},
          'status': 'healthy',
          'checked_at': stamp,
          'next_check_at': _now
              .add(const Duration(minutes: 20))
              .toUtc()
              .toIso8601String(),
          'note': 'Two changes are ready for review.',
        },
      },
      '/api/v1/agent-teams/presets/1' => {
        'id': 1,
        'slots': [
          {
            'id': 42,
            'preset_id': 1,
            'display_name': 'Release coordinator',
            'role': 'lead',
            'provider': 'codex-cli',
            'launch_options': {'model': 'gpt-5.2', 'reasoning_effort': 'high'},
          },
          {
            'display_name': 'Review desk',
            'role': 'reviewer',
            'provider': 'claude-code',
          },
        ],
      },
      '/api/v1/factory/campaigns' => {
        'schema_version': 1,
        'campaigns': [
          {
            'id': 7,
            'selector': 'milestone:Sample release',
            'status': 'active',
            'team': {'id': 1, 'name': 'Release crew'},
            'started_at': stamp,
            'source': {'kind': 'live', 'as_of': stamp},
            'merged': {'value': 34},
            'in_scope': {'value': 63},
          },
        ],
        'total': 1,
        'counts': {'live': 1, 'finished': 0},
        'has_more': false,
        'next_cursor': null,
      },
      _ => throw StateError('Unexpected read: $uri'),
    };
    return ok({...snapshot, 'generated_at': stamp});
  }

  @override
  void close() => pending?.complete(const FactoryResponse(503, []));
}

const _console = {
  'id': 7,
  'actor_id': 3,
  'preset_id': 1,
  'state': 'running',
  'my_role': 'type',
};

void main() {
  setUp(mockRecentControllerHistory);
  TestWidgetsFlutterBinding.ensureInitialized();
  setUpAll(loadSdkFonts);

  for (final mode in Brightness.values) {
    for (final (screen, scale) in [
      for (final screen in [
        'overview',
        'overview_host',
        'work',
        'item',
        'picker',
        'teams',
        'supervisor',
        'console',
        'members',
        'campaigns',
        ..._historyScreens,
        'about',
        'controller_old',
        'controller_new',
        'loading',
        'stale',
        'unavailable',
        'forbidden',
        'sign_in',
      ])
        (screen, 1.0),
      for (final screen in [
        'overview',
        'overview_host',
        'work',
        'item',
        'picker',
        'teams',
        'supervisor',
        'console',
        'members',
        'campaigns',
        ..._historyScreens,
        'about',
        'controller_old',
        'controller_new',
        'loading',
        'stale',
        'unavailable',
        'forbidden',
        'sign_in',
      ])
        (screen, 2.0),
    ]) {
      final scaleSuffix = scale == 1.0 ? '' : '_200pct';
      testWidgets(
        '$screen at phone width, ${scale}x text in ${mode.name}',
        (t) async {
          t.view.devicePixelRatio = 1;
          t.view.physicalSize = const Size(390, 844);
          t.platformDispatcher.platformBrightnessTestValue = mode;
          t.platformDispatcher.textScaleFactorTestValue = scale;
          addTearDown(t.platformDispatcher.clearTextScaleFactorTestValue);
          addTearDown(t.view.reset);
          addTearDown(t.platformDispatcher.clearPlatformBrightnessTestValue);

          // Decode before mounting the app, outside the fake widget clock.
          // Otherwise an image can still be blank after pumpAndSettle.
          const warmup = SizedBox.shrink();
          await t.pumpWidget(warmup);
          final suffix = mode == Brightness.dark ? '-dark' : '';
          final warmupContext = t.element(find.byWidget(warmup));
          await t.runAsync(() async {
            for (final asset in [
              'assets/brand/synth_city_mark.png',
              'assets/brand/albiex-logo-compact$suffix.png',
            ]) {
              await precacheImage(AssetImage(asset), warmupContext);
            }
          });

          const frame = ValueKey('golden-frame');
          final client = FactoryClient(transport: _Seed(screen), now: () => _now);
          if (screen == 'overview_host') {
            await client.authMe(PhoneSession(Uri.parse('http://127.0.0.1:18765'), 'token'));
          }
          await t.pumpWidget(
            RepaintBoundary(
              key: frame,
              child: SynthMobile(client: client),
            ),
          );
          await t.pumpAndSettle();
          Future<void> tap(Finder target) async {
            await t.tap(target.hitTestable());
            await t.pumpAndSettle();
          }

          if (['work', 'item', 'picker', 'stale'].contains(screen)) {
            await tap(find.byKey(const ValueKey('nav-work')));
            final row = find.text('Fixture issue 132');
            expect(row, findsOneWidget);
            expect(find.text('63 issues in scope'), findsOneWidget);
            expect(find.text('Sample release'), findsOneWidget);
            if (screen == 'stale') {
              await refreshVisible(t);
              expect(find.text('Retry'), findsOneWidget);
              expect(row, findsOneWidget);
            }
            if (screen == 'item') {
              await tap(row);
              expect(find.text('Work item'), findsOneWidget);
            } else if (screen == 'picker') {
              await tap(find.byKey(const ValueKey('work-team')));
              expect(find.byKey(const ValueKey('team-all')), findsOneWidget);
            }
          } else if (['teams', 'supervisor', 'console', 'members'].contains(screen)) {
            await tap(find.byKey(const ValueKey('nav-teams')));
            final team = find.byKey(const ValueKey('team-1'));
            expect(team, findsOneWidget);
            if (screen != 'teams') {
              await tap(team);
              expect(find.text('Release Supervisor'), findsOneWidget);
              if (screen == 'members') {
                final members = find.text('Team members');
                await t.ensureVisible(members);
                await tap(members);
                expect(find.text('Release coordinator'), findsOneWidget);
                expect(find.text('Watch terminal'), findsOneWidget);
              }
            }
          } else if (_historyScreens.contains(screen)) {
            await tap(find.byKey(const ValueKey('nav-campaigns')));
            final open = find.byKey(const ValueKey('open-retrospective-9'));
            if (screen != 'finished_campaign') {
              await t.ensureVisible(open);
              await tap(open);
              expect(find.text(screen == 'not_recorded' ? 'Not recorded' : '4 of 6 items timed'), findsOneWidget);
              if (screen == 'retrospective') {
                // Check the text as well as the pixels: accepting a new golden
                // must never reintroduce an ambiguous date in either record.
                for (final prefix in ['As of ', 'Release coordinator · ']) {
                  expect(find.textContaining('${prefix}Fri, Dec 4, 2026'), findsOneWidget);
                }
                expect(find.textContaining(RegExp(r'\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b')), findsNothing);
              }
            } else {
              expect(open, findsOneWidget);
            }
          } else if (screen == 'campaigns') {
            await tap(find.byKey(const ValueKey('nav-campaigns')));
            expect(find.text('34 of 63 merged'), findsOneWidget);
          } else if (screen == 'about') {
            await tap(find.byTooltip('More options'));
            await tap(find.text('About'));
            expect(find.text('Read-only by default'), findsOneWidget);
            expect(find.text('Controller version $supportedVersion'), findsOneWidget);
          } else if (screen == 'controller_old' || screen == 'controller_new') {
            expect(find.text('Overview unavailable'), findsNothing);
            expect(
              find.text(screen == 'controller_old' ? 'Controller too old' : 'Controller too new'),
              findsOneWidget,
            );
          } else if (screen == 'overview') {
            expect(find.text('Live'), findsOneWidget);
            expect(t.widget<RawImage>(find.byType(RawImage)).image, isNotNull);
          }
          if (screen == 'console') {
            await t.scrollUntilVisible(find.text('Role: Owner'), 200);
            await t.ensureVisible(find.text('Watch terminal'));
            await t.pumpAndSettle();
          }
          if (screen == 'overview' || screen == 'supervisor') {
            final headline = find.text('34 of 63 done');
            await t.scrollUntilVisible(headline, 200);
            await t.pumpAndSettle();
            expect(headline, findsOneWidget);
            expect(find.text('2 closed without delivery'), findsOneWidget);
            // Prove the campaign remains reachable, then capture the entry view.
            Scrollable.of(t.element(headline)).position.jumpTo(0);
            await t.pumpAndSettle();
          }
          if (screen == 'overview_host') {
            final last = find.text('Not started yet: Release crew');
            await t.scrollUntilVisible(last, 200);
            await Scrollable.ensureVisible(t.element(last), alignment: 1);
            await t.pumpAndSettle();
            expect(find.text('Main disk is almost full (holds new work)'), findsOneWidget);
          }
          if (screen == 'overview') {
            final work = find.text('Work · Sample release');
            await t.scrollUntilVisible(work, 200);
            final position = Scrollable.of(t.element(work)).position;
            await t.ensureVisible(work);
            await t.pumpAndSettle();
            expect(find.text('View all 2'), findsOneWidget);
            await expectLater(
              find.byKey(frame),
              matchesGoldenFile('goldens/overview_work_${mode.name}$scaleSuffix.png'),
            );
            if (scale == 2.0) {
              // The single column puts Deferred below the first Work screen.
              await t.scrollUntilVisible(find.text('Deferred'), 200);
              await t.pumpAndSettle();
              await expectLater(
                find.byKey(frame),
                matchesGoldenFile('goldens/overview_deferred_${mode.name}$scaleSuffix.png'),
              );
            }
            position.jumpTo(0);
            await t.pumpAndSettle();
          }
          await expectLater(
            find.byKey(frame),
            matchesGoldenFile('goldens/${screen}_${mode.name}$scaleSuffix.png'),
          );
        },
        variant: TargetPlatformVariant.only(TargetPlatform.android),
      );
    }
  }
}
