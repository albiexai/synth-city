part of 'factory_client.dart';

final class AttentionReason {
  const AttentionReason._(this.label, this.workItemId);

  final String label;
  // Null only in a team summary: the destination is that same team.
  final int? workItemId;
}

final class AttentionPreview {
  const AttentionPreview._(
    this.rows,
    this.complete,
    this.validUntil,
    this.contextNote,
  );

  static const unknown = AttentionPreview._([], false, null, null);
  final List<AttentionReason> rows;
  final bool complete;
  final DateTime? validUntil;
  final String? contextNote;
}

int? _optionalId(Object? value) => value == null ? null : _positiveId(value);

typedef _RankedReason = ({int priority, AttentionReason reason});

int _rank(_RankedReason a, _RankedReason b) {
  final priority = a.priority.compareTo(b.priority);
  if (priority != 0) return priority;
  final item = (a.reason.workItemId ?? 0).compareTo(b.reason.workItemId ?? 0);
  return item != 0 ? item : a.reason.label.compareTo(b.reason.label);
}

// Validate beyond the third result: a bad trailing row makes coverage unknown,
// but must not discard the reasons (or unrelated observations) we could read.
final class _Evidence {
  _Evidence(this.complete);
  bool complete;
  final _top = <_RankedReason>[];
  final notes = <String>{};

  bool read(void Function() decode) {
    try {
      decode();
      return true;
    } on FactoryReadException {
      complete = false;
      return false;
    }
  }

  bool rows(Object? value, void Function(_Json) decode) {
    if (value is! List) {
      complete = false;
      return false;
    }
    var valid = true;
    for (final row in value) {
      if (!read(() => decode(_expect<_Json>(row)))) valid = false;
    }
    return valid;
  }

  void add(int priority, String text, {int? item, int? issue}) {
    final label = issue == null ? text : '$text · #$issue';
    final entry = (priority: priority, reason: AttentionReason._(label, item));
    // One destination per item; distinct team-wide reasons can share the team.
    final prior = _top.indexWhere(
      (r) =>
          r.reason.workItemId == item &&
          (item != null || r.reason.label == label),
    );
    if (prior >= 0) {
      if (_rank(entry, _top[prior]) >= 0) return;
      _top.removeAt(prior);
    } else if (_top.length == 3 && _rank(entry, _top.last) >= 0) {
      return;
    }
    _top.add(entry);
    _top.sort(_rank);
    if (_top.length > 3) _top.removeLast();
  }

  AttentionPreview finish([DateTime? validUntil]) => AttentionPreview._(
    List.unmodifiable(_top.map((entry) => entry.reason)),
    complete,
    validUntil,
    notes.isEmpty ? null : (notes.toList()..sort()).join(' · '),
  );
}

AttentionPreview _overviewAttention(
  _Envelope envelope,
  OverviewAutomation automation,
) {
  final data = envelope.data;
  final evidence = _Evidence(data['reminder_attention_complete'] == true);
  evidence.rows(data['reminder_attention'], (row) {
    _positiveId(row['scope_id']);
    final count = _count(row['reminder_count']);
    final cap = _positiveId(row['reminder_cap']);
    if (count < cap) throw const FactoryReadException();
    final item = _optionalId(row['work_item_id']);
    switch (row['kind']) {
      case 'workspace_release':
        final issue = _positiveId(row['issue_number']);
        if (item == null) {
          evidence.notes.add('Workspace release overdue');
        } else {
          evidence.add(
            0,
            'Workspace release overdue',
            item: item,
            issue: issue,
          );
        }
      case 'backlog_reconcile':
        // The scope, owner and issue numbers are not mobile route IDs.
        final issues = row['issue_numbers'];
        if (item != null ||
            issues is! List ||
            issues.any((id) => id is! int || id <= 0)) {
          throw const FactoryReadException();
        }
        evidence.notes.add('Backlog requests unanswered');
      default:
        throw const FactoryReadException();
    }
  });
  evidence.read(() {
    final raw = _expect<_Json>(data['automation']);
    final runtime = _expect<_Json>(raw['runtime']);
    if (automation.scheduler == SchedulerState.unknown ||
        automation.mode == AutomationMode.unknown ||
        runtime['reason_code'] != null ||
        _parseInstant(runtime['observed_at']).isAfter(envelope.generatedAt)) {
      evidence.complete = false;
    }
    if (automation.scheduler == SchedulerState.stopped)
      evidence.notes.add('Scheduler stopped');
    if (automation.mode == AutomationMode.recoveryOnly)
      evidence.notes.add('Recovery-only mode');
    final configured = automation.configured;
    final eligible = automation.eligible;
    final enabled = _count(raw['enabled_scopes']);
    final paused = _count(raw['paused_scopes']);
    final blocked = _count(raw['intake_blocked_scopes']);
    final unknown = _count(raw['intake_unknown_scopes']);
    final never = _count(raw['never_polled_scopes']);
    final stale = _count(raw['stale_scopes']);
    if (configured == null ||
        eligible == null ||
        enabled + paused != configured ||
        eligible + blocked + unknown != configured ||
        paused > blocked ||
        never + stale > eligible) {
      throw const FactoryReadException();
    }
    if (unknown != 0 || stale != 0 || never != 0) evidence.complete = false;
    if (blocked != 0)
      evidence.notes.add(
        'Intake blocked in $blocked ${blocked == 1 ? 'scope' : 'scopes'}',
      );
    if (never != 0 || stale != 0)
      evidence.notes.add('Repository polling incomplete');
  });
  return evidence.finish();
}

const _actionLabels = {
  'review_pr': 'PR review',
  'merge_pr': 'PR merge',
  'inspect_attempt': 'Attempt inspection',
  'inspect_checkpoint': 'Recovery decision',
  'milestone_acceptance': 'Milestone acceptance',
  'pilot_decision': 'Pilot decision',
  'scope_clarification': 'Scope clarification',
  'provide_evidence': 'Evidence',
};

// Dispatch attention is collected before human_actions checks current PRs and
// assessment revisions. A resolved, historical or unready action must still
// shadow that less specific dispatch observation (including an unbound issue).
const _dispatchGate = {
  'review_pr': 'human_review',
  'merge_pr': 'human_review',
  'inspect_attempt': 'attempt_stopped',
  'inspect_checkpoint': 'recovery_decision',
};

AttentionPreview _teamAttention(_Json data, DateTime now) {
  final coverage = data['coverage_reason'];
  final evidence = _Evidence(
    data['coverage_complete'] == true &&
        data['next_actor_coverage_complete'] == true &&
        coverage is List &&
        coverage.isEmpty &&
        (!data.containsKey('reminder_attention_complete') ||
            data['reminder_attention_complete'] == true),
  );
  DateTime? deadline;
  evidence.read(() {
    final checked = _parseInstant(data['checked_at']);
    final until = _parseInstant(data['valid_until']);
    if (checked.isAfter(now) || !until.isAfter(checked))
      throw const FactoryReadException();
    deadline = until;
    if (!until.isAfter(now)) evidence.complete = false;
  });

  final handledIssues = <(String, int, int)>{};
  final handledItems = <(String, int)>{};
  final actions = data['human_actions'];
  final actionsValid = evidence.rows(actions, (row) {
    final kind = row['kind'];
    final label = _actionLabels[kind];
    if (label == null) throw const FactoryReadException();
    final scope = _positiveId(row['scope_id']);
    final issue = _positiveId(row['issue_number']);
    final item = _optionalId(row['work_item_id']);
    final gate = _dispatchGate[kind];
    if (gate != null) {
      handledIssues.add((gate, scope, issue));
      if (item != null) handledItems.add((gate, item));
    }
    final current = _expect<bool>(row['assessment_current']);
    if (row['source'] != 'leader' && row['source'] != 'dispatch')
      throw const FactoryReadException();
    switch (row['state']) {
      case 'historical':
      case 'resolved':
        return;
      case 'waiting_for_prerequisites':
        if (!current) evidence.complete = false;
        return;
      case 'pr_identity_unavailable':
      case 'pr_unavailable':
      case 'head_changed':
        evidence.complete = false;
        return;
      case 'requested':
      case 'context_pending':
        if (!current) throw const FactoryReadException();
        final pending = row['state'] == 'context_pending';
        if (pending) evidence.complete = false;
        evidence.add(
          pending ? 1 : 0,
          pending ? '$label details pending' : '$label requested',
          item: item,
          issue: issue,
        );
      default:
        throw const FactoryReadException();
    }
  });

  final hold = data['hold_code'];
  if (!data.containsKey('hold_code')) evidence.complete = false;
  switch (hold) {
    case null:
      break;
    case 'hold':
      evidence.add(4, 'Team on hold');
    case 'recovery_only':
      evidence.add(4, 'Team in recovery-only mode');
    default: // Includes hold_unavailable: not evidence that a hold exists.
      evidence.complete = false;
  }
  final attentionValid = evidence.rows(data['attention'], (row) {
    final code = _expect<String>(row['code']);
    final item = _optionalId(row['work_item_id']);
    final scope = _optionalId(row['scope_id']);
    final issue = _optionalId(row['issue_number']);
    switch (code) {
      case 'hold':
      case 'recovery_only':
      case 'hold_unavailable':
        if (code != hold || code == 'hold_unavailable')
          throw const FactoryReadException();
        return; // A mirror of hold_code, not a second request.
      case 'unanswered_request_incomplete':
        evidence.complete = false;
        return;
      case 'team_idle': // The Leader, not the Director, takes the next turn.
        return;
      case 'unanswered_request': // Agent-to-agent mail, not a Director ask.
        return;
      case 'human_review':
      case 'attempt_stopped':
      case 'recovery_decision':
        if (item == null && (issue == null || scope == null))
          throw const FactoryReadException();
        if (!actionsValid ||
            (item != null && handledItems.contains((code, item))) ||
            (scope != null &&
                issue != null &&
                handledIssues.contains((code, scope, issue))))
          return;
        final label = switch (code) {
          'human_review' => 'PR review requested',
          'attempt_stopped' => 'Attempt stopped',
          _ => 'Recovery decision needed',
        };
        evidence.add(2, label, item: item, issue: issue);
      case 'owner_stalled':
        // An owner stall can coincide with a stopped attempt whose next step
        // is the Leader's. Only the explicit decision gate is a Director row.
        if (item == null) throw const FactoryReadException();
        evidence.notes.add('Work owner stalled');
      case 'observation_pause':
        if (item == null) throw const FactoryReadException();
        evidence.add(3, 'Observation paused', item: item, issue: issue);
      case 'milestone_routing_conflict':
        if (scope == null) throw const FactoryReadException();
        evidence.add(3, 'Milestone claimed by multiple teams');
      default:
        throw const FactoryReadException();
    }
  });
  evidence.rows(data['required_ci_unreadable'], (row) {
    if (row['code'] != 'required_ci_unreadable' ||
        !const {
          'permission_missing',
          'workflow_missing',
          'api_error',
          'unknown',
        }.contains(row['reason'])) {
      throw const FactoryReadException();
    }
    _positiveId(row['scope_id']);
    evidence.add(
      2,
      'Required CI cannot be read',
      item: _positiveId(row['work_item_id']),
      issue: _positiveId(row['issue_number']),
    );
  });
  evidence.rows(data['waiting_input'], (row) {
    final slot = _positiveId(row['slot_id']);
    final reason = row['reason'];
    final refusal = reason == 'provider_refusal';
    if (row['label'] != null &&
        row['label'] !=
            (refusal ? 'Blocked: provider refusal' : 'Waiting for input')) {
      throw const FactoryReadException();
    }
    if (refusal) {
      evidence.notes.add('Provider refused a member request');
      return;
    }
    final wait = switch (reason) {
      'question' => 'has an unanswered prompt',
      'sign_in' => 'is waiting for sign-in',
      'trust' => 'is waiting for workspace trust',
      _ => throw const FactoryReadException(),
    };
    evidence.add(5, 'Member in slot $slot $wait');
  });
  final actors = data['next_actors'];
  if (actors is! List ||
      actors.any(
        (v) => !const {
          'owner',
          'leader',
          'reviewer',
          'operator',
          'controller',
        }.contains(v),
      )) {
    evidence.complete = false;
  }
  // `operator` is also emitted for gates whose current PR is unavailable or
  // not ready. Never turn a suppressed action back into a generic request.
  if (actors is List && actors.contains('operator') && evidence._top.isEmpty) {
    if (actionsValid &&
        actions is List &&
        actions.isEmpty &&
        attentionValid &&
        hold == null &&
        data.containsKey('hold_code')) {
      evidence.add(6, 'Director is the next actor');
    } else {
      evidence.complete = false;
    }
  }
  return evidence.finish(deadline);
}
