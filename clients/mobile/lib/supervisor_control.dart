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

/// The controller said that it did it.
final class SupervisorChanged extends SupervisorChange {
  const SupervisorChanged();
}

/// The controller refused. The code is null when it could not be read.
final class SupervisorRefused extends SupervisorChange {
  const SupervisorRefused(this.code);
  final String? code;
}

/// No answer says what happened. [found] is the newest session of the same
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
        return const SupervisorChanged();
      }
      if (status >= 400 && status < 500) {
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
