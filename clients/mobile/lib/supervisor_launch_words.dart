/// Fixed words for the launch of a Supervisor. The controller's own text is
/// never shown.
library;

import 'factory_client.dart';

const harnessNames = {'claude-code': 'Claude Code', 'codex-cli': 'Codex CLI'};
const _asks =
    'It stops at each prompt until you answer. Chat messages wait too. Each '
    'chat answer needs a permission there. What your own settings already '
    'allow, and ';

/// Each permission mode with its limits per harness, in the words of the web
/// form. Full access is not offered on a phone.
const permissionModeWords = {
  'unattended': (
    'Work without asking',
    {
      'claude-code':
          'It can use Mail, git, GitHub and its own checkout. Read-only '
          'commands also run. Everything else is refused, without a question. '
          'It does not load your own Claude settings, plugins or skills. This '
          'is not a security barrier: an allowed git or gh command can start '
          'other programs.',
      'codex-cli':
          'It can use Mail, GitHub and its own checkout, and it can reach the '
          'network. It cannot commit, stage changes or create a branch; it '
          'hands code changes to a builder.',
    },
  ),
  'ask': (
    'Ask in the terminal',
    {
      'claude-code': '${_asks}reads in its checkout, run without a prompt.',
      'codex-cli': '${_asks}commands that only read, run without a prompt.',
    },
  ),
};

/// The restart refusals that another launch can solve.
const launchSolves = {
  'supervisor_restart_unbound':
      'The team is no longer tied to this Supervisor.',
  'supervisor_model_incompatible':
      'That model uses a different launch configuration. Choose a model.',
  'supervisor_permission_mode_not_allowed':
      'This factory does not allow that permission mode. Choose a mode.',
};

const _refusals = {
  ...launchSolves,
  'supervisor_end_unproven':
      'The old Supervisor may still run. The controller could not confirm '
      'that its process ended. Nothing was started. Wait a minute, then try '
      'again.',
  'supervisor_control_required': 'This sign-in cannot control the Supervisor.',
  'supervisor_session_active':
      'Your Supervisor is already running. Nothing was changed.',
  'team_has_other_supervisor':
      'A team you chose has another Supervisor. Nothing was changed.',
  'supervisor_launch_failed':
      'The Supervisor did not start. Try again. If it fails again, ask an '
      'admin to look at the factory.',
  'supervisor_checkout_failed':
      'The copy of the repository could not be prepared. Check that the '
      'repository is reachable, then launch again.',
  'supervisor_checkout_mismatch':
      'The repository folder does not match the GitHub repository. An admin '
      'must check it.',
  'supervisor_trust_busy':
      'Claude Code agents are running on this factory. Stop them, or launch '
      'the Supervisor with Codex.',
  'supervisor_trust_refused':
      'The folder could not be trusted for the agent. An admin must check the '
      'factory.',
  'supervisor_mail_unavailable':
      'Agent Mail could not be set up for this harness. Check the harness on '
      'the factory, or choose another one.',
  'supervisor_mail_server_unproven':
      'The factory could not confirm its Mail server in Codex. Launch once '
      'with “Ask in the terminal”, trust the folder, stop, then launch again.',
  'supervisor_spawn_failed':
      'The terminal of the Supervisor did not start. Launch again.',
  'supervisor_launch_context_changed':
      'Your teams changed during the launch. Nothing was started. Launch '
      'again.',
  'supervisor_scope_mismatch': 'That repository does not belong to the team.',
  'not_team_director': 'Only a Director of this team can do this.',
};

/// The text for a refused launch. A known failed step says more than the
/// general "did not start".
String launchRefusalText(String? code, [String? step]) {
  // As the web page: a known step says more than a code with no words.
  final shown =
      (code == 'supervisor_launch_failed' || !_refusals.containsKey(code)) &&
          _refusals.containsKey(step)
      ? step
      : code;
  if (shown == null) return 'The controller refused the request.';
  return _refusals[shown] ?? 'The controller refused the request · $shown';
}

/// What the controller says about a launched session.
String launchStateText(SupervisorState state) => switch (state) {
  SupervisorState.running => 'Your Supervisor is running.',
  SupervisorState.starting =>
    'Your Supervisor is starting. It is not running yet.',
  SupervisorState.failed => 'The Supervisor did not start.',
  _ => 'The factory reports this session as ${state.name}.',
};

/// The text after an unclear launch. [found] is null when the list could not
/// be read. Of several matches none is chosen.
String launchLookupText(List<SupervisorSession>? found) => switch (found) {
  null =>
    'The factory has not confirmed the launch. The session list cannot be '
        'read. See the Supervisor page on the web app.',
  [] => 'The factory has not confirmed the launch.',
  [final only] => launchStateText(only.state),
  _ =>
    'The list shows more than one new session, so none is chosen. See the '
        'Supervisor page on the web app.',
};
