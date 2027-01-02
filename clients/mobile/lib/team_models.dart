part of 'factory_client.dart';

final class UnknownTeam extends FactoryReadException {
  const UnknownTeam();

  @override
  String toString() => 'No team with that ID.';
}

final class TeamMember {
  const TeamMember._(
    this.slotId,
    this.name,
    this.role,
    this.harness,
    this.model,
    this.effort,
  );

  final int? slotId;
  final String? name;
  final String? role;
  final String? harness;
  final String? model;
  final String? effort;

  static String? _text(Object? value) {
    final text = _expect<String?>(value);
    return text == null || text.trim().isEmpty ? null : text;
  }

  // [geography.]vendor.model, or an already bare model. A dot inside
  // the model introduces a numeric version, not another provider segment.
  static final _bedrockRegion = RegExp(r'^(?:us|eu|apac|au|jp|global|ca|sa)\.');
  static final _bedrockVendor = RegExp(r'[a-z][a-z0-9-]*\.(?=[a-z])');
  static final _modelName = RegExp(
    r'^[a-z][a-z0-9_-]*(?:\.[0-9][a-z0-9_-]*)*(?::[0-9]+)?$',
    caseSensitive: false,
  );

  static String? _bedrockModel(Object? value) {
    final id = _text(value)?.trim();
    if (id == null) return null;
    final region = _bedrockRegion.matchAsPrefix(id);
    final vendor = _bedrockVendor.matchAsPrefix(id, region?.end ?? 0);
    if (region != null && vendor == null) return null;
    final model = vendor == null ? id : id.substring(vendor.end);
    return _modelName.hasMatch(model) ? model : null;
  }

  static List<TeamMember> _members(_Json data, int presetId) {
    if (_positiveId(data['id']) != presetId) throw const FactoryReadException();
    final slots = _expect<List<Object?>>(data['slots']);
    // IDs are database slot IDs, not positions, mail members or sessions.
    final seen = <int>{};
    final duplicates = <int>{};
    for (final value in slots) {
      final id = _expect<_Json>(value)['id'];
      if (id is int && id > 0 && !seen.add(id)) duplicates.add(id);
    }
    return List<TeamMember>.unmodifiable(
      slots.map((value) {
        final slot = _expect<_Json>(value);
        final id = slot['id'];
        final parent = slot['preset_id'];
        final options = _expect<_Json?>(slot['launch_options']);
        final harness = switch (_text(slot['provider'])) {
          'claude-code' => 'Claude Code',
          'codex-cli' => 'Codex CLI',
          'copilot-cli' => 'Copilot CLI',
          'opencode-cli' => 'OpenCode',
          'pi-cli' => 'Pi',
          'muse-cli' => 'Muse Code',
          'antigravity-cli' => 'Antigravity CLI',
          _ => null,
        };
        return TeamMember._(
          parent is int &&
                  parent == presetId &&
                  id is int &&
                  id > 0 &&
                  !duplicates.contains(id)
              ? id
              : null,
          _text(slot['display_name']),
          _text(slot['role']),
          harness,
          _text(options?['model']) ?? _bedrockModel(options?['bedrock_model']),
          _text(options?['reasoning_effort']),
        );
      }),
    );
  }
}

final class TeamPreset {
  const TeamPreset._(
    this.id,
    this.name,
    this.description,
    this.autonomyEnabled,
    this.dispatchPaused,
    this.memberCount,
  );

  final int id;
  final String name;
  final String? description;
  final bool? autonomyEnabled, dispatchPaused;
  // All configured slots (including disabled ones), not live sessions.
  final int? memberCount;

  static List<TeamPreset> _roster(_Json data) {
    final rows = _expect<List<Object?>>(data['presets']);
    final ids = <int>{};
    return List<TeamPreset>.unmodifiable(
      rows.map((value) {
        final row = _expect<_Json>(value);
        final id = _positiveId(row['id']);
        final name = _expect<String>(row['name']);
        if (!ids.add(id) || name.trim().isEmpty) {
          throw const FactoryReadException();
        }
        final description = _expect<String?>(row['description'])?.trim();
        return TeamPreset._(
          id,
          name,
          description == null || description.isEmpty ? null : description,
          _expect<bool?>(row['autonomy_enabled']),
          _expect<bool?>(row['dispatch_paused']),
          _expect<List<Object?>?>(row['slots'])?.length,
        );
      }),
    );
  }
}

final class TeamSummary {
  const TeamSummary._(
    this.supervisor,
    this.supervisorSource,
    this.activeCampaign,
    this.attentionPreview,
  );

  // Null means that the controller supplied no observation, not that it
  // observed an unbound team. The legacy `supervisor: "none"` is not a report.
  final SupervisorObservation? supervisor;

  /// Who set the Supervisor: 'team' (this team) or 'factory' (the default).
  /// Null: there is none, or the controller did not say.
  final String? supervisorSource;
  final TeamCampaignProgress? activeCampaign;
  final AttentionPreview attentionPreview;

  static TeamSummary _decode(_Json data, int requestedId, DateTime now) {
    if (_positiveId(data['preset_id']) != requestedId) {
      throw const FactoryReadException();
    }
    final value = data['supervisor_observation'];
    return TeamSummary._(
      value == null ? null : SupervisorObservation._decode(value),
      switch (data['supervisor_source']) {
        final String source when source == 'team' || source == 'factory' =>
          source,
        _ => null,
      },
      TeamCampaignProgress._active(data['campaign']),
      _teamAttention(data, now),
    );
  }
}

/// Team progress is reported by the summary, not inferred from list measures.
final class TeamCampaignProgress {
  const TeamCampaignProgress._(
    this.done,
    this.inScope,
    this.closed,
    this.stale,
  );

  final int? done, inScope, closed;
  final bool stale;

  static TeamCampaignProgress? _active(Object? value) {
    if (value == null) return null;
    final campaign = _expect<_Json>(value);
    final status = campaign['campaign_status'];
    if (status != 'active' && status != 'finishing') return null;
    int? count(String key) =>
        campaign[key] == null ? null : _count(campaign[key]);
    return TeamCampaignProgress._(
      count('done_count'),
      count('in_scope_count'),
      count('closed_without_delivery_count'),
      campaign['backlog_stale'] == true,
    );
  }
}

final class SupervisorObservation {
  const SupervisorObservation._({
    required this.status,
    required this.actorId,
    required this.actorName,
    required this.checkedAt,
    required this.nextCheckAt,
    required this.note,
    required this.overdue,
  });

  final String status;
  final int? actorId;
  final String? actorName;
  final DateTime? checkedAt;
  final DateTime? nextCheckAt;
  final String? note;
  final bool overdue;

  // The controller stores UTC. Like the TUI, accept legacy observations
  // without offsets as UTC here, never as the device's local time.
  static DateTime? _time(Object? value) =>
      value == null ? null : _parseInstant(value, allowNaiveUtc: true);

  static SupervisorObservation _decode(Object? value) {
    final data = _expect<_Json>(value);
    final status = _expect<String>(data['status']);
    final actor = data['actor_id'];
    final actorId = actor == null ? null : _positiveId(actor);
    final address = _expect<_Json?>(data['address']);
    if (address != null && _positiveId(address['actor_id']) != actorId) {
      throw const FactoryReadException();
    }
    final checkedAt = _time(data['checked_at']);
    final nextCheckAt = _time(data['next_check_at']);
    final note = _expect<String?>(data['note']);
    final attention = _expect<String?>(data['attention']);
    final overdue = attention == 'Supervisor check-in overdue';
    // Never invent a binding, infer health from these times, or attach a
    // report to an actor the controller has not identified.
    final compatible = switch (status) {
      'none' =>
        actorId == null &&
            checkedAt == null &&
            nextCheckAt == null &&
            (note == null || note.isEmpty) &&
            !overdue,
      'healthy' || 'late' =>
        actorId != null &&
            checkedAt != null &&
            nextCheckAt != null &&
            (status != 'healthy' || !overdue),
      'absent' => actorId != null,
      _ => null, // A new display state has no known status-specific invariants.
    };
    if (compatible == false) throw const FactoryReadException();
    final unknown = compatible == null || (attention != null && !overdue);
    return SupervisorObservation._(
      status: unknown ? 'unknown' : status,
      actorId: actorId,
      actorName: _expect<String?>(address?['display_name']),
      checkedAt: checkedAt,
      nextCheckAt: nextCheckAt,
      note: note,
      overdue: !unknown && overdue,
    );
  }
}

final class TeamRepository {
  const TeamRepository._(this.id, this.name);

  final int id;
  final String name; // owner/repository

  static List<TeamRepository> _list(_Json data, int presetId) => [
    for (final value in _expect<List<Object?>>(data['scopes']))
      if (_expect<_Json>(value) case final row
          when row['preset_id'] == presetId)
        TeamRepository._(
          _positiveId(row['id']),
          '${_expect<String>(row['repo_owner'])}/'
          '${_expect<String>(row['repo_name'])}',
        ),
  ];
}

/// What the factory offers for a launch of one team with one harness.
final class SupervisorLaunchOptions {
  const SupervisorLaunchOptions._(
    this.defaultModel,
    this.defaultEffort,
    this.models,
    this.permissionModes,
    this.efforts,
    this.hostWarning,
  );

  final String? defaultModel, defaultEffort;
  final List<String> models; // Only those that can be selected.
  final List<String> permissionModes, efforts;

  /// The factory's sentence about a critical host problem, cleaned and
  /// bounded. Null when there is none, and from an older factory.
  final String? hostWarning;

  static String? _warning(Object? value) {
    if (value is! String) return null;
    final line = value.replaceAll(_unprintable, ' ').trim();
    return line.isEmpty ? null : String.fromCharCodes(line.runes.take(300));
  }

  static final _unprintable = RegExp(r'[\p{Cc}\p{Cf}\s]+', unicode: true);

  static SupervisorLaunchOptions _decode(_Json data) {
    List<String> words(String key) => [
      for (final value in _expect<List<Object?>>(data[key]))
        _expect<String>(value),
    ];
    return SupervisorLaunchOptions._(
      TeamMember._text(data['default_model']),
      TeamMember._text(data['default_effort']),
      [
        for (final value in _expect<List<Object?>>(data['team_models']))
          if (_expect<_Json>(value) case final row
              when row['selectable'] == true)
            _expect<String>(row['model']),
      ],
      words('permission_modes'),
      words('efforts'),
      _warning(data['host_warning']),
    );
  }
}
