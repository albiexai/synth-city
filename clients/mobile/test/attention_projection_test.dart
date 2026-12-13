import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

import 'factory_fixture.dart';

final _now = DateTime.utc(2026, 9, 30, 12);
final _origin = Uri.parse('https://factory.example');

final class _Reply implements FactoryTransport {
  _Reply(this.json);
  final Map<String, dynamic> json;
  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async =>
      ok(json);
  @override
  void close() {}
}

FactoryClient _client(Map<String, dynamic> data) {
  final client = FactoryClient(transport: _Reply(data), now: () => _now);
  addTearDown(client.close);
  return client;
}

Map<String, dynamic> _overview() {
  final data = fixture('overview', 'normal');
  // A genuinely complete, empty observation, including the additive sources.
  data['automation'] = <String, Object?>{
    'configured_scopes': 0,
    'enabled_scopes': 0,
    'paused_scopes': 0,
    'intake_eligible_scopes': 0,
    'intake_blocked_scopes': 0,
    'intake_unknown_scopes': 0,
    'never_polled_scopes': 0,
    'stale_scopes': 0,
    'runtime': <String, Object?>{
      'scheduler_state': 'running',
      'mode': 'normal',
      'observed_at': _now.toIso8601String(),
      'reason_code': null,
    },
  };
  return data;
}

Map<String, Object?> _reminder(int? item, int issue) => {
  'kind': 'workspace_release',
  'scope_id': 820,
  'work_item_id': item,
  'issue_number': issue,
  'reminder_count': 3,
  'reminder_cap': 3,
  'owner_name': 'private wire text',
  'owner_slot_id': 230,
};

Map<String, dynamic> _team() => {
  'preset_id': 8,
  'checked_at': _now.toIso8601String(),
  'valid_until': _now.add(const Duration(seconds: 15)).toIso8601String(),
  'coverage_complete': true,
  'coverage_reason': [],
  'hold_code': null,
  'next_actor_coverage_complete': true,
  'next_actors': [],
  'attention': [],
  'waiting_input': [],
  'human_actions': [],
  'required_ci_unreadable': [],
  'campaign': {'campaign_status': 'active', 'in_scope_count': 11},
};

Map<String, Object?> _action({
  int? item = 54,
  int scope = 9,
  int issue = 3,
  String kind = 'review_pr',
  String state = 'requested',
  bool current = true,
}) => {
  'scope_id': scope,
  'issue_number': issue,
  'work_item_id': item,
  'kind': kind,
  'state': state,
  'assessment_current': current,
  'source': 'dispatch',
};

Future<AttentionPreview> _teamPreview(Map<String, dynamic> data) async =>
    (await _client(data).teamSummary(_origin, 8)).attentionPreview;
Future<AttentionPreview> _overviewPreview(Map<String, dynamic> data) async =>
    (await _client(data).overview(_origin)).attentionPreview;

void main() {
  test(
    'Overview shows three distinct item destinations regardless of wire order',
    () async {
      final reminders = [
        for (final item in [31, 4, 27, 8, 4]) _reminder(item, item + 500),
      ];
      for (final order in [reminders, reminders.reversed.toList()]) {
        final preview = await _overviewPreview(
          _overview()..['reminder_attention'] = order,
        );
        expect(preview.complete, isTrue);
        expect(preview.rows.map((r) => r.workItemId), [4, 8, 27]);
        expect(preview.rows.first.label, 'Workspace release overdue · #504');
        expect(preview.contextNote, isNull);
      }
    },
  );

  test(
    'unbound release, backlog and automation are context, never route IDs',
    () async {
      final json = _overview()
        ..['reminder_attention'] = [
          _reminder(null, 76),
          {
            'kind': 'backlog_reconcile',
            'scope_id': 88,
            'issue_numbers': [2, 99],
            'owner_slot_id': 101,
            'owner_name': 'private wire text',
            'reminder_count': 5,
            'reminder_cap': 4,
          },
        ];
      json['automation']['runtime']['scheduler_state'] = 'stopped';
      json['automation'].addAll({
        'configured_scopes': 2,
        'enabled_scopes': 2,
        'intake_blocked_scopes': 2,
      });
      final preview = await _overviewPreview(json);
      expect(preview.rows, isEmpty);
      expect(preview.contextNote, contains('Workspace release overdue'));
      expect(preview.contextNote, contains('Backlog requests unanswered'));
      expect(preview.contextNote, contains('Scheduler stopped'));
      expect(preview.contextNote, contains('Intake blocked in 2 scopes'));
      expect(preview.contextNote, isNot(contains('private wire text')));
    },
  );

  test(
    'trailing invalid reminder or coverage flag cannot hide known evidence or imply clear',
    () async {
      final reminders = [
        for (var i = 1; i <= 4; i++) _reminder(10 + i, 70 + i),
      ];
      for (final bad in [
        null,
        8,
        {..._reminder(800, 8), 'kind': 'later'},
        {..._reminder(800, 8), 'reminder_count': 0},
        {..._reminder(800, 8), 'work_item_id': '800'},
      ]) {
        final preview = await _overviewPreview(
          _overview()..['reminder_attention'] = [...reminders, bad],
        );
        expect(preview.complete, isFalse);
        expect(preview.rows.map((r) => r.workItemId), [11, 12, 13]);
      }
      for (final flag in [null, 'true', false]) {
        final json = _overview()..['reminder_attention'] = [reminders.first];
        if (flag == null) {
          json.remove('reminder_attention_complete');
        } else {
          json['reminder_attention_complete'] = flag;
        }
        final preview = await _overviewPreview(json);
        expect(preview.complete, isFalse);
        expect(preview.rows.single.workItemId, 11);
      }
    },
  );

  test(
    'zero is not missing, contradictory, stale or unknown automation',
    () async {
      final clear = await _overviewPreview(_overview());
      expect(clear.complete, isTrue);
      expect(clear.contextNote, isNull);
      expect(clear.rows, isEmpty);
      for (final data in [
        _overview()..remove('reminder_attention'),
        _overview()..remove('automation'),
        _overview()..['automation']['runtime']['mode'] = 'new-mode',
        _overview()..['automation']['runtime']['observed_at'] = false,
        _overview()..['automation']['intake_blocked_scopes'] = 1,
        _overview()..['automation'].remove('stale_scopes'),
        _overview()
          ..['automation'].addAll({
            'configured_scopes': 1,
            'enabled_scopes': 1,
            'intake_unknown_scopes': 1,
          }),
        _overview()
          ..['automation'].addAll({
            'configured_scopes': 1,
            'enabled_scopes': 1,
            'intake_eligible_scopes': 1,
            'stale_scopes': 1,
          }),
      ]) {
        final overview = await _client(data).overview(_origin);
        expect(overview.counts['total'], data['counts']['total']);
        expect(overview.attentionPreview.complete, isFalse);
      }
    },
  );

  test(
    'terminal or unready actions shadow dispatch mirrors, not other repositories',
    () async {
      for (final state in [
        'historical',
        'resolved',
        'waiting_for_prerequisites',
        'head_changed',
        'pr_unavailable',
        'pr_identity_unavailable',
      ]) {
        final team = _team()
          ..['human_actions'] = [
            _action(item: null, state: state, current: state != 'historical'),
          ]
          ..['attention'] = [
            {
              'code': 'human_review',
              'scope_id': 9,
              'issue_number': 3,
              'work_item_id': 54,
            },
            {
              'code': 'human_review',
              'scope_id': 10,
              'issue_number': 3,
              'work_item_id': 55,
            },
          ]
          ..['next_actors'] = ['operator'];
        final preview = await _teamPreview(team);
        expect(preview.rows.single.workItemId, 55, reason: state);
        team['attention'] = [];
        expect(
          (await _teamPreview(team)).rows,
          isEmpty,
          reason: 'no generic operator fallback for $state',
        );
      }
    },
  );

  test(
    'item, unbound action and current team retain their actual identities',
    () async {
      final team = _team()
        ..['human_actions'] = [
          _action(),
          _action(),
          _action(item: null, issue: 90, kind: 'scope_clarification'),
        ]
        ..['attention'] = [
          {
            'code': 'human_review',
            'scope_id': 9,
            'issue_number': 3,
            'work_item_id': 54,
          },
          {'code': 'hold'},
        ]
        ..['hold_code'] = 'hold'
        ..['next_actors'] = ['operator'];
      final preview = await _teamPreview(team);
      expect(preview.complete, isTrue);
      expect(preview.rows.map((r) => (r.label, r.workItemId)), [
        ('Scope clarification requested · #90', null),
        ('PR review requested · #3', 54),
        ('Team on hold', null),
      ]);
    },
  );

  test(
    'context pending is partial; unknown or obsolete action cannot imply an actionable gate',
    () async {
      final team = _team()
        ..['human_actions'] = [_action(state: 'context_pending')];
      final pending = await _teamPreview(team);
      expect(pending.complete, isFalse);
      expect(pending.rows.single.label, contains('details pending'));
      for (final action in [
        _action(current: false),
        _action(state: 'future'),
        _action(kind: 'future'),
        {..._action(), 'source': 'unknown'},
        {..._action(), 'assessment_current': null},
      ]) {
        final preview = await _teamPreview(
          team
            ..['human_actions'] = [action]
            ..['attention'] = [
              {'code': 'human_review', 'work_item_id': 54},
            ]
            ..['next_actors'] = ['operator'],
        );
        expect(preview.complete, isFalse);
        expect(preview.rows, isEmpty);
      }
    },
  );

  test(
    'an escalated owner does not resurrect a historical stopped attempt',
    () async {
      final preview = await _teamPreview(
        _team()
          ..['human_actions'] = [
            _action(
              kind: 'inspect_attempt',
              state: 'historical',
              current: false,
            ),
          ]
          ..['attention'] = [
            for (final code in ['attempt_stopped', 'owner_stalled'])
              {
                'code': code,
                'scope_id': 9,
                'issue_number': 3,
                'work_item_id': 54,
              },
          ]
          ..['next_actors'] = ['operator'],
      );
      expect(preview.rows, isEmpty);
      expect(preview.complete, isFalse);
      expect(preview.contextNote, contains('Work owner stalled'));
    },
  );

  test(
    'native interactive prompts are distinct from a provider refusal or an agent turn',
    () async {
      final team = _team()
        ..['attention'] = [
          {'code': 'team_idle'},
          {'code': 'unanswered_request'},
        ]
        ..['next_actors'] = ['owner', 'leader', 'reviewer', 'controller']
        ..['waiting_input'] = [
          {
            'slot_id': 77,
            'reason': 'provider_refusal',
            'label': 'Blocked: provider refusal',
          },
        ];
      final refused = await _teamPreview(team);
      expect(refused.rows, isEmpty);
      expect(refused.contextNote, contains('Provider refused'));
      for (final reason in ['sign_in', 'trust', 'question']) {
        final row = (await _teamPreview(
          team
            ..['waiting_input'] = [
              {
                'slot_id': 77,
                'reason': reason,
                'label': 'Waiting for input',
                'prompt': 'private wire text',
              },
            ],
        )).rows.single;
        expect(row.workItemId, isNull);
        expect(row.label, contains('slot 77'));
        expect(row.label, isNot(contains('private wire text')));
      }
      final next = await _teamPreview(
        _team()..['next_actors'] = ['owner', 'operator'],
      );
      expect(next.rows.single.label, 'Director is the next actor');
      expect(next.rows.single.workItemId, isNull);
    },
  );

  test(
    'unreadable CI navigates to the work item, not the issue, actor, PR or scope',
    () async {
      final preview = await _teamPreview(
        _team()
          ..['required_ci_unreadable'] = [
            {
              'code': 'required_ci_unreadable',
              'label': 'Required CI cannot be read',
              'scope_id': 9,
              'issue_number': 70,
              'work_item_id': 99,
              'actor_id': 43,
              'pr_number': 11,
              'since': _now.toIso8601String(),
              'reason': 'permission_missing',
              'next_steps': ['private wire text'],
            },
          ],
      );
      expect(preview.complete, isTrue);
      expect(preview.rows.single.workItemId, 99);
      expect(preview.rows.single.label, 'Required CI cannot be read · #70');
    },
  );

  test(
    'all six team sources and the observation flags are needed for a known empty state',
    () async {
      final clear = await _teamPreview(_team());
      expect(clear.complete, isTrue);
      expect(clear.rows, isEmpty);
      expect(clear.validUntil, _now.add(const Duration(seconds: 15)));
      for (final field in [
        'checked_at',
        'valid_until',
        'hold_code',
        'coverage_complete',
        'next_actor_coverage_complete',
        'coverage_reason',
        'attention',
        'required_ci_unreadable',
        'waiting_input',
        'human_actions',
        'next_actors',
      ]) {
        expect(
          (await _teamPreview(_team()..remove(field))).complete,
          isFalse,
          reason: field,
        );
      }
      for (final (field, bad) in <(String, Object?)>[
        ('coverage_complete', false),
        ('next_actor_coverage_complete', false),
        ('reminder_attention_complete', false),
        (
          'coverage_reason',
          [
            {'code': 'pause_limit'},
          ],
        ),
        ('hold_code', 'hold_unavailable'),
        ('hold_code', 0),
        ('next_actors', ['future']),
        (
          'attention',
          [
            {'code': 'unanswered_request_incomplete'},
          ],
        ),
        (
          'attention',
          [
            {'code': 'future'},
          ],
        ),
        ('waiting_input', null),
        (
          'waiting_input',
          [
            {'slot_id': 1, 'reason': 'future'},
          ],
        ),
        (
          'required_ci_unreadable',
          [
            {'code': 'required_ci_unreadable', 'work_item_id': -1},
          ],
        ),
        ('human_actions', 7),
        ('valid_until', _now.toIso8601String()),
        ('checked_at', '2026-02-31T12:00:00Z'),
        ('checked_at', '2026-09-30T12:00:01Z'),
        ('valid_until', '2026-09-30T12:00:30'),
      ]) {
        final team = await _client(
          _team()..[field] = bad,
        ).teamSummary(_origin, 8);
        expect(team.attentionPreview.complete, isFalse, reason: field);
        expect(team.activeCampaign?.inScope, 11, reason: field);
      }
      final expired = await _teamPreview(
        _team()
          ..['checked_at'] = '2026-09-30T11:59:30Z'
          ..['valid_until'] = _now.toIso8601String()
          ..['human_actions'] = [_action()],
      );
      expect(expired.complete, isFalse);
      expect(expired.validUntil, _now);
      expect(expired.rows.single.workItemId, 54);
    },
  );
}
