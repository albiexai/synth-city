part of 'factory_client.dart';

/// The only requests that change a Supervisor. There is no general POST.
enum SupervisorPost {
  launch,
  stop,
  restart;

  String _path(int? id) =>
      this == launch ? _supervisorPath : '$_supervisorPath/$id/$name';
}

/// What a stop or a restart led to.
sealed class SupervisorChange {
  const SupervisorChange();
}

/// The controller answered with the state that the session has now.
final class SupervisorChanged extends SupervisorChange {
  const SupervisorChanged(this.state);
  final SupervisorState state;
}

/// The controller refused. The code is null when it could not be read.
final class SupervisorRefused extends SupervisorChange {
  const SupervisorRefused(this.code);
  final String? code;
}

/// No clear answer says what happened. [found] is the newest session of the same
/// Supervisor, or null when the list could not be read.
final class SupervisorUnconfirmed extends SupervisorChange {
  const SupervisorUnconfirmed(this.found);
  final SupervisorSession? found;
}

extension SupervisorControl on FactoryClient {
  Future<FactoryResponse> postSupervisor(
    Uri origin,
    SupervisorPost action, {
    int? id,
    Map<String, Object?> body = const {},
    void Function()? beforeSend,
  }) async {
    if (action != SupervisorPost.launch && (id == null || id <= 0)) {
      throw const FactoryReadException();
    }
    return _request(
      origin,
      action._path(id),
      post: body,
      beforeSend: beforeSend,
    );
  }

  Future<SupervisorChange> stopSupervisor(
    Uri origin,
    SupervisorSession session,
  ) => _change(origin, SupervisorPost.stop, session, const {});

  Future<SupervisorChange> restartSupervisor(
    Uri origin,
    SupervisorSession session, {
    required bool resume,
  }) => _change(origin, SupervisorPost.restart, session, {
    'mode': resume ? 'resume' : 'plain',
  });

  /// Throws when nothing was changed: the request did not leave, or the
  /// controller refused the sign-in, the access or the rate.
  Future<SupervisorChange> _change(
    Uri origin,
    SupervisorPost action,
    SupervisorSession session,
    Map<String, Object?> body,
  ) async {
    var sent = false;
    try {
      final response = await postSupervisor(
        origin,
        action,
        id: session.id,
        body: body,
        beforeSend: () => sent = true,
      );
      final status = response.statusCode;
      if (status == HttpStatus.ok || status == HttpStatus.created) {
        // A stop can answer while the pane still runs. Only these states say
        // what happened. Any other answer is looked up.
        final state = _answeredState(response.body);
        if (action == SupervisorPost.stop
            ? state == SupervisorState.stopped ||
                  state == SupervisorState.stopping
            : state == SupervisorState.running) {
          return SupervisorChanged(state!);
        }
      } else if (status >= 400 && status < 500) {
        return SupervisorRefused(response.detailCode);
      }
    } on SignInRequired {
      rethrow;
    } on ReadForbidden {
      rethrow;
    } on FactoryRateLimited {
      rethrow;
    } on FactoryReadException {
      if (!sent) rethrow;
    }
    // Never post again. A restart makes a new session, so read the list: the
    // newest session of this Supervisor comes first.
    try {
      final listed = await supervisorSessions(origin);
      return SupervisorUnconfirmed(
        listed.where((s) => s.actorId == session.actorId).firstOrNull,
      );
    } on SignInRequired {
      rethrow;
    } on FactoryReadException {
      return const SupervisorUnconfirmed(null);
    }
  }
}

/// The choices of one launch. An empty model or effort is the team default.
typedef SupervisorLaunchRequest = ({
  int team,
  int scope,
  String provider,
  String? model,
  String? effort,
  String mode,
});

/// A launch with no clear answer. A match is a session with a higher number than
/// [after], for this team and harness, that the user owns.
typedef SupervisorMark = ({int after, int team, String provider});

/// What a launch led to.
sealed class SupervisorStart {
  const SupervisorStart();
}

/// The controller answered with the state that the new session has.
final class SupervisorStarted extends SupervisorStart {
  const SupervisorStarted(this.state);
  final SupervisorState state;
}

final class SupervisorStartRefused extends SupervisorStart {
  const SupervisorStartRefused(this.code, this.step);
  final String? code, step;
}

/// The list was read after an unclear answer. Null: it could not be read.
final class SupervisorLookedUp extends SupervisorStart {
  const SupervisorLookedUp(this.mark, this.found);
  final SupervisorMark mark;
  final List<SupervisorSession>? found;
}

/// Nothing was sent: the list could not be read first.
final class SupervisorNotSent extends SupervisorStart {
  const SupervisorNotSent();
}

/// Nothing was sent: the old Supervisor is still active.
final class SupervisorOldActive extends SupervisorStart {
  const SupervisorOldActive();
}

bool supervisorIsActive(SupervisorState state) => const {
  SupervisorState.starting,
  SupervisorState.running,
  SupervisorState.stopping,
}.contains(state);

extension SupervisorLaunching on FactoryClient {
  /// Reads the list, then sends one launch. With a [pending] mark, a session
  /// that arrived late is shown and nothing is sent. Nothing is sent while the
  /// Supervisor [oldActor] is still active.
  Future<SupervisorStart> launchSupervisor(
    Uri origin,
    SupervisorLaunchRequest request, {
    bool confirmExternalStopped = false,
    SupervisorMark? pending,
    int? oldActor,
  }) async {
    final List<SupervisorSession> listed;
    try {
      listed = await supervisorSessions(origin);
    } on SignInRequired {
      rethrow;
    } on FactoryReadException {
      return pending == null
          ? const SupervisorNotSent()
          : SupervisorLookedUp(pending, null);
    }
    if (pending != null) {
      final found = _matches(listed, pending);
      if (found.isNotEmpty) return SupervisorLookedUp(pending, found);
    }
    if (listed.any(
      (s) => s.actorId == oldActor && supervisorIsActive(s.state),
    )) {
      return const SupervisorOldActive();
    }
    final SupervisorMark mark = (
      after: listed.fold(0, (highest, s) => s.id > highest ? s.id : highest),
      team: request.team,
      provider: request.provider,
    );
    var sent = false;
    try {
      final response = await postSupervisor(
        origin,
        SupervisorPost.launch,
        body: {
          'preset_id': request.team,
          'scope_id': request.scope,
          'provider': request.provider,
          'model': request.model,
          'effort': request.effort,
          'permission_mode': request.mode,
          if (confirmExternalStopped) 'confirm_external_stopped': true,
        },
        beforeSend: () => sent = true,
      );
      final status = response.statusCode;
      if (status == HttpStatus.ok || status == HttpStatus.created) {
        if (_answeredState(response.body) case final state?) {
          return SupervisorStarted(state);
        }
      } else if (status >= 400 &&
          status < 500 &&
          response.detailCode != 'supervisor_launch_unconfirmed') {
        return SupervisorStartRefused(
          response.detailCode,
          _failedStep(response.body),
        );
      }
    } on SignInRequired {
      rethrow;
    } on ReadForbidden {
      rethrow;
    } on FactoryRateLimited {
      rethrow;
    } on FactoryReadException {
      if (!sent) rethrow;
    }
    return lookForLaunch(origin, mark);
  }

  /// Read-only. It never sends the launch again.
  Future<SupervisorLookedUp> lookForLaunch(
    Uri origin,
    SupervisorMark mark,
  ) async {
    try {
      return SupervisorLookedUp(
        mark,
        _matches(await supervisorSessions(origin), mark),
      );
    } on SignInRequired {
      rethrow;
    } on FactoryReadException {
      return SupervisorLookedUp(mark, null);
    }
  }
}

List<SupervisorSession> _matches(
  List<SupervisorSession> listed,
  SupervisorMark mark,
) => [
  for (final s in listed)
    if (s.id > mark.after &&
        s.presetId == mark.team &&
        s.role == SupervisorRole.type &&
        s.provider == mark.provider)
      s,
];

String? _failedStep(List<int> body) {
  try {
    if (jsonDecode(utf8.decode(body)) case {'failure_code': final String code}) {
      return code;
    }
  } on FormatException {
    // An unreadable answer names no step.
  }
  return null;
}

SupervisorState? _answeredState(List<int> body) {
  try {
    if (jsonDecode(utf8.decode(body)) case {'state': final String state}) {
      return SupervisorState.values.asNameMap()[state];
    }
  } on FormatException {
    // An unreadable answer says nothing.
  }
  return null;
}
