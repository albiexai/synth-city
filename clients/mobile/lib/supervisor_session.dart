part of 'factory_client.dart';

const _supervisorPath = '/api/v1/supervisor-sessions';

enum SupervisorState {
  starting,
  running,
  stopping,
  stopped,
  lost,
  failed,
  unknown,
}

/// What the signed-in user may do in the Supervisor's terminal.
enum SupervisorRole { type, watch }

/// A ticket and the socket that it opens have one purpose.
enum SupervisorPurpose { watch, type }

final class SupervisorSessionGone extends FactoryReadException {
  const SupervisorSessionGone();

  @override
  String toString() => 'Supervisor session no longer available.';
}

/// Sign-in is off on the controller. It then refuses every session route.
final class SupervisorNeedsSignIn extends FactoryReadException {
  const SupervisorNeedsSignIn();

  @override
  String toString() => 'Supervisor sessions need sign-in.';
}

/// A one-use terminal grant.
final class TerminalTicket {
  const TerminalTicket._(this._token);

  final String _token;

  /// The ticket goes to its socket as this WebSocket subprotocol.
  String get protocol => 'deck-terminal.$_token';
}

final class SupervisorSession {
  const SupervisorSession._({
    required this.id,
    required this.actorId,
    required this.presetId,
    required this.scopeId,
    required this.permissionMode,
    required this.provider,
    required this.model,
    required this.effort,
    required this.state,
    required this.role,
    required this.endReason,
    required this.waitingSince,
    required this.waitingReason,
    required this.canRestart,
    required this.canResume,
  });

  final int id;
  final int actorId;
  final int presetId;
  final int? scopeId;
  final String? permissionMode;
  final String? provider;
  final String? model;
  final String? effort;
  final SupervisorState state;
  final SupervisorRole role;
  final String? endReason;

  /// The controller's hints for the owner. It checks again on the request.
  final bool canRestart, canResume;

  /// Both are set only by a single-session read, while the Supervisor waits
  /// for input.
  final DateTime? waitingSince;
  final String? waitingReason;

  static SupervisorSession _decode(Object? value) {
    final row = _expect<_Json>(value);
    final waiting = _expect<_Json?>(row['waiting_input']);
    return SupervisorSession._(
      id: _positiveId(row['id']),
      actorId: _positiveId(row['actor_id']),
      presetId: _positiveId(row['preset_id']),
      scopeId: row['scope_id'] == null ? null : _positiveId(row['scope_id']),
      permissionMode: TeamMember._text(row['permission_mode']),
      provider: TeamMember._text(row['provider']),
      model: TeamMember._text(row['model']),
      effort: TeamMember._text(row['effort']),
      state:
          SupervisorState.values.asNameMap()[_expect<String>(row['state'])] ??
          SupervisorState.unknown,
      // Only the exact word allows typing.
      role: row['my_role'] == 'type'
          ? SupervisorRole.type
          : SupervisorRole.watch,
      endReason: TeamMember._text(row['end_reason']),
      canRestart: row['can_restart'] == true,
      canResume: row['can_resume'] == true,
      waitingSince: waiting == null
          ? null
          : _parseInstant(waiting['since'], allowNaiveUtc: true),
      waitingReason: waiting == null
          ? null
          : TeamMember._text(waiting['reason']),
    );
  }
}
