import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'read_components.dart';
import 'relative_time.dart';

/// What the team page knows about its Supervisor session.
typedef SupervisorLook = ({
  SupervisorSession? session,
  FactoryReadException? failure,
});

/// A failed session read must not hide the team summary. Sign-in and rate
/// limit refusals still go to the page.
Future<SupervisorLook> lookAtSupervisor(
  FactoryClient client,
  Uri origin,
  int teamId,
) async {
  try {
    return (
      session: await client.teamSupervisor(origin, teamId),
      failure: null,
    );
  } on SignInRequired {
    rethrow;
  } on FactoryRateLimited {
    rethrow;
  } on FactoryReadException catch (error) {
    return (session: null, failure: error);
  }
}

/// What the selected phone session may do. Without it (no session) the card
/// offers nothing.
class PhoneControl extends InheritedWidget {
  const PhoneControl({
    super.key,
    required this.allowed,
    required this.signInAgain,
    required super.child,
  });

  /// The factory's answer for the session. Null: the factory is older than 4.7.
  final bool? allowed;
  final VoidCallback signInAgain;

  @override
  bool updateShouldNotify(PhoneControl oldWidget) =>
      oldWidget.allowed != allowed || oldWidget.signInAgain != signInAgain;
}

class SupervisorCard extends StatelessWidget {
  const SupervisorCard({
    super.key,
    required this.look,
    required this.onWatch,
    this.actions,
  });
  final SupervisorLook look;

  /// Stop and restart, for the owner whose phone session allows control.
  final Widget Function(SupervisorSession)? actions;

  /// Gets a running session.
  final ValueChanged<SupervisorSession> onWatch;

  @override
  Widget build(BuildContext context) {
    final control = context.dependOnInheritedWidgetOfExactType<PhoneControl>();
    final card = _session(context, control?.allowed == true);
    if (control == null || control.allowed == true) return card;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        card,
        if (control.allowed == null)
          const Text(
            'Control from a phone needs a factory with version 4.7 or later.',
          )
        else
          TextButton.icon(
            onPressed: control.signInAgain,
            icon: const Icon(Icons.login),
            label: const Text('Sign in again to control it'),
          ),
      ],
    );
  }

  Widget _session(BuildContext context, bool allowed) {
    if (look.failure case final failure?) {
      final signIn = failure is SupervisorNeedsSignIn;
      return ReadNotice(
        icon: signIn ? Icons.login : Icons.cloud_off_outlined,
        title: signIn
            ? 'Supervisor sessions need sign-in'
            : 'Supervisor session unavailable',
        message: switch (failure) {
          SupervisorNeedsSignIn() =>
            'Turn on sign-in on the controller. Then sign in on this phone.',
          ReadForbidden(:final message) => message,
          _ => 'Refresh to read it again.',
        },
      );
    }
    final session = look.session;
    if (session == null) {
      return const ReadNotice(
        icon: Icons.terminal_outlined,
        title: 'No Supervisor session',
        message: 'This team has no session that you can see.',
      );
    }
    final state = session.state.name;
    final (icon, tone) = switch (session.state) {
      SupervisorState.running => (Icons.play_circle_outline, ChipTone.success),
      SupervisorState.lost || SupervisorState.failed => (
        Icons.warning_amber_outlined,
        ChipTone.warning,
      ),
      _ => (Icons.info_outline, ChipTone.quiet),
    };
    final card = ReadCard(
      child: MergeSemantics(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              'Supervisor session',
              style: Theme.of(context).textTheme.labelMedium,
            ),
            const SizedBox(height: 6),
            StatusChip(
              label: 'State: ${state[0].toUpperCase()}${state.substring(1)}',
              icon: icon,
              tone: tone,
            ),
            Text(
              session.role == SupervisorRole.type
                  ? 'Role: Owner'
                  : 'Role: Watch only',
            ),
            if (session.waitingReason case final reason?)
              Text('Waiting for input · $reason'),
            if (session.waitingSince case final since?)
              Text('Since ${compactLocalTime(context, since)}'),
          ],
        ),
      ),
    );
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        card,
        if (session.state == SupervisorState.running)
          TextButton.icon(
            onPressed: () => onWatch(session),
            icon: const Icon(Icons.visibility_outlined),
            label: const Text('Watch terminal'),
          ),
        if (actions case final actions?
            when allowed && session.role == SupervisorRole.type)
          actions(session),
      ],
    );
  }
}

/// The host warning before a Supervisor starts. The person can go on.
class HostWarning extends StatelessWidget {
  const HostWarning(this.words, {super.key});

  final String words;

  @override
  Widget build(BuildContext context) => Semantics(
    liveRegion: true,
    child: StatusChip(
      label: words,
      icon: Icons.warning_amber_outlined,
      tone: ChipTone.warning,
    ),
  );
}
