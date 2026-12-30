import { ApiHttpError } from '@/lib/api'

export interface ErrorText { title: string; detail: string }

/** One fixed text for each refusal code. The server's own text is never shown (S6 global constraint). */
export const SUPERVISOR_ERRORS: Record<string, ErrorText> = {
  supervisor_session_active: { title: 'Your Supervisor is already running', detail: 'It was launched from another tab or device. It is shown here. Nothing was changed.' },
  external_supervisor_recent: { title: 'Another Supervisor checked in recently', detail: 'Stop the other one, then confirm that you stopped it.' },
  team_has_other_supervisor: { title: 'A team you chose has another Supervisor', detail: 'Choose a team that has no Supervisor of its own, then launch again. Nothing was changed.' },
  supervisor_identity_unproven: { title: 'The factory could not confirm this Supervisor', detail: 'Its terminal no longer matches the one that was launched. Stop it and launch again.' },
  supervisor_resume_unverified: { title: 'The last conversation cannot be resumed', detail: 'The factory could not confirm which conversation it was. Start fresh instead.' },
  supervisor_end_unproven: { title: 'The old Supervisor may still run', detail: 'The factory could not confirm that its process has ended. Nothing was started. Wait a minute, then try again. If this stays, ask an admin to check its terminal on the factory.' },
  supervisor_restart_unbound: { title: 'This Supervisor cannot be restarted', detail: 'The team is no longer tied to it. Use Launch with other settings to launch a Supervisor again.' },
  supervisor_writer_busy: { title: 'Someone else is typing', detail: 'Wait until they stop, then try again. Nothing was sent.' },
  supervisor_terminal_not_allowed: { title: 'You can watch this Supervisor but not type', detail: '' },
  supervisor_sessions_require_signin: { title: 'Supervisor sessions need sign-in', detail: 'Sign in with your own account. The Director key cannot own a Supervisor.' },
  supervisor_pane_fenced: { title: "The Supervisor's terminal is closed to input", detail: 'The factory is checking it again after a restart. Watch it, and try again in a minute.' },
  supervisor_stop_pending: { title: 'The Supervisor is still stopping', detail: 'Wait a minute, then try again.' },
  supervisor_launch_failed: { title: 'The Supervisor did not start', detail: 'Try again. If it fails again, ask an admin to look at the factory.' },
  supervisor_tmux_wrapper_missing: { title: 'This factory’s tmux cannot run a Supervisor', detail: 'Nothing was started. An admin must put the installation’s tmux wrapper on the controller’s PATH and check its layout file.' },
  supervisor_tmux_unavailable: { title: 'The factory could not reach the Supervisors’ tmux', detail: 'Nothing was started. Launch again in a minute. If it fails again, an admin can check tmux under Installation → Checks.' },
  supervisor_checkout_failed: { title: 'The Supervisor’s copy of the repository could not be prepared', detail: 'Check that the team’s repository is reachable, then launch again. If it fails again, an admin can find the cause in the factory log.' },
  supervisor_checkout_mismatch: { title: 'The repository folder does not match the team’s GitHub repository', detail: 'An admin must check that the team’s repository folder is a clone of its GitHub repository. Then launch again.' },
  supervisor_trust_busy: { title: 'Claude Code agents are running on this factory', detail: 'Stop them, or launch the Supervisor with Codex.' },
  supervisor_trust_refused: { title: 'The folder could not be trusted for the agent', detail: 'An admin must check the agent configuration helper on the factory. Then launch again.' },
  supervisor_mail_unavailable: { title: 'Agent Mail could not be set up for this harness', detail: 'Check that the harness is installed on the factory and the factory upgrade is complete. Then launch again, or choose another harness.' },
  supervisor_mail_server_unproven: { title: 'The factory could not confirm its Mail server in Codex', detail: 'Codex must trust the folder first. Launch once with “Ask in the terminal”, trust the folder there, stop the Supervisor, then launch again. If you cannot choose that, or it does not help, ask an admin to check the Codex settings.' },
  supervisor_permission_mode_not_allowed: { title: 'This factory does not allow that permission mode', detail: 'Nothing was changed. Stop the Supervisor if it runs, then use Launch with other settings and choose another mode.' },
  supervisor_permission_mode_unknown: { title: 'The factory does not know that permission mode', detail: 'Nothing was started. Reload the page, then choose again.' },
  supervisor_spawn_failed: { title: 'The Supervisor’s terminal did not start', detail: 'Launch again. If it fails again, an admin can find the cause in the factory log.' },
  supervisor_launch_unconfirmed: { title: 'The factory could not confirm the launch', detail: 'Wait a minute and reload this page before you launch again.' },
  supervisor_launch_context_changed: { title: 'Your teams changed during the launch', detail: 'Nothing was started. Launch again.' },
  supervisor_scope_mismatch: { title: 'That repository does not belong to the team', detail: 'Choose a repository of the team, then launch again.' },
  supervisor_model_incompatible: { title: 'That model uses a different launch configuration', detail: 'Choose a compatible team model or the team default.' },
  supervisor_session_missing: { title: 'That Supervisor no longer exists', detail: 'Reload the page.' },
  supervisor_session_not_owner: { title: 'Only the owner can do this', detail: 'This Supervisor belongs to another user.' },
  supervisor_attachment_missing: { title: 'That screenshot is unavailable', detail: 'It may have been deleted. Reopen this Supervisor to refresh the list.' },
  supervisor_pane_gone: { title: 'The Supervisor’s pane is gone', detail: 'Launch a Supervisor again before pasting.' },
  pane_busy: { title: 'The Supervisor’s pane is busy', detail: 'Exit copy mode and try again.' },
  'Unsupported image type': { title: 'Choose a supported image', detail: 'Use a PNG, JPEG, GIF, or WebP file.' },
  'Daily attachment limit reached for this session': { title: 'Daily screenshot limit reached', detail: 'You can still paste an image already attached to this session.' },
  admin_required: { title: 'An admin must assign the owner', detail: 'Ask a factory admin to make this change.' },
  'User not found': { title: 'That user is unavailable', detail: 'Choose an active factory user.' },
  supervisor_actor_missing: { title: 'That Supervisor is unavailable', detail: 'Refresh the page to see the current list.' },
  browser_actor_not_assignable: { title: 'This browser identity cannot own a Supervisor', detail: 'Choose an external Supervisor to assign.' },
  actor_owned_by_other_user: { title: 'Another user already owns this Supervisor', detail: 'Refresh the page to see its current owner.' },
  actor_bound_to_other_users_team: { title: 'Choose a Director of every team this Supervisor serves', detail: 'The selected user does not direct every bound team.' },
  not_team_director: { title: 'You are not a Director of this team', detail: 'Ask a Director of the team to add you, or choose another team.' },
  conversation_channel_off: { title: 'This chat app is not set up', detail: 'An admin can set it up on the factory.' },
  conversation_no_supervisor: { title: 'You have no Supervisor to link', detail: 'Launch your Supervisor for a team first. Then link the chat.' },
  conversation_code_limit: { title: 'Too many codes', detail: 'You asked for many codes in the last hour. Try again later.' },
  conversation_link_missing: { title: 'That chat is no longer linked', detail: 'The list now shows the current chats.' },
  signin_required: { title: 'Sign in needed', detail: 'Your sign-in ended. Sign in again to use your Supervisor.' },
}
const FALLBACK: ErrorText = { title: 'The request was refused', detail: 'Reload the page and try again.' }

export const errorCode = (error: unknown): string | null =>
  error instanceof ApiHttpError ? error.detailCode ?? error.blockCode ?? error.code ?? null : null

/** The fixed text for any failure. A code the page does not know gets the fallback, never the server's text. */
export function supervisorErrorText(error: unknown): ErrorText {
  const code = errorCode(error)
  // #2564: the failed launch step names the cause, unless the code itself is a more specific one this page knows.
  const step = error instanceof ApiHttpError ? error.failureCode : undefined
  const specific = code !== null && code !== 'supervisor_launch_failed' && Object.hasOwn(SUPERVISOR_ERRORS, code)
  if (!specific && step !== undefined && Object.hasOwn(SUPERVISOR_ERRORS, step)) return SUPERVISOR_ERRORS[step]
  return code !== null && Object.hasOwn(SUPERVISOR_ERRORS, code) ? SUPERVISOR_ERRORS[code] : FALLBACK
}
