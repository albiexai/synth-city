export type SupervisorProvider = 'claude-code' | 'codex-cli'
export type SupervisorState = 'starting' | 'running' | 'stopping' | 'stopped' | 'lost' | 'failed'

/** One row of `GET /supervisor-sessions`. Only the fields the page shows: the server sends no secret here. */
export interface SupervisorSession {
  id: number
  actor_id: number
  owner_user_id: number
  preset_id: number
  scope_id: number
  provider: SupervisorProvider | string
  model: string | null
  effort: string | null
  /** How it asks for permission. A session from before this field asks in the terminal. */
  permission_mode?: string | null
  state: SupervisorState | string
  created_at: string
  started_at: string | null
  ended_at: string | null
  end_reason: string | null
  /** The admin who stopped another person's Supervisor. */
  stopped_by_admin_id?: number | null
  /** The teams that a running Supervisor acts for now. An empty list: it runs, but it serves no team. */
  serves?: number[] | null
  /** What the caller may do in the terminal: the owner types, a watcher only watches. */
  my_role: 'type' | 'watch'
  /** Hints for the owner. The restart itself checks again and can still refuse. */
  can_restart: boolean
  can_resume: boolean
  /** It was started with the current chat rules. Without them, chat needs a fresh start. */
  chat_ready?: boolean
}

/** Current service is known from `serves`; a launch preset alone only records launch context. */
export function servingFact(session: SupervisorSession, teamNames: ReadonlyMap<number, string>) {
  if (session.serves == null) {
    return { label: 'Launched for', value: teamNames.get(session.preset_id) ?? 'a team' }
  }
  return {
    label: 'Serves',
    value: session.serves.length === 0 ? 'no team' : session.serves.map((id) => teamNames.get(id) ?? `Team #${id}`).join(', '),
  }
}

export interface ChatChannel { channel: string; set_up: boolean; connected: boolean }
/** One linked chat. Its owner's answer also has the chat's id. It is left out here, because no page shows it. */
export interface ChatLink {
  id: number
  channel: string
  actor_id: number
  owner_user_id: number
  linked_at: string
  receives_unprompted: boolean
  serves_team: boolean
}
export interface ChatCode { code: string; expires_at: string }
export interface SupervisorChoice { actor_id: number; teams: { id: number; name: string }[] }
const CHANNEL_LABELS: Record<string, string> = { slack: 'Slack', whatsapp: 'WhatsApp' }
export const channelLabel = (channel: string) => CHANNEL_LABELS[channel] ?? 'Unknown chat app'

export interface SupervisorSessionDetail extends SupervisorSession {
  waiting_input: { reason: string; since: string } | null
}

export interface SupervisorLaunchRequest {
  preset_id: number
  scope_id: number
  provider: SupervisorProvider
  model?: string | null
  effort?: string | null
  /** Left out: the factory's default. */
  permission_mode?: string
  confirm_external_stopped?: boolean
}

export interface SupervisorLaunchOptions {
  default_model: string | null
  default_effort: string | null
  /** The modes that the factory allows. The first one is its default. */
  permission_modes?: string[]
  /** A problem of the host holds new work (#3705). The launch can go on. An older factory does not send it. */
  host_warning?: string | null
  team_models: { model: string; slot_names: string[]; selectable: boolean }[]
}

export type RestartMode = 'resume' | 'plain'

export const PROVIDER_LABELS: Record<string, string> = { 'claude-code': 'Claude Code', 'codex-cli': 'Codex CLI' }
export const providerLabel = (provider: string) => PROVIDER_LABELS[provider] ?? 'Unknown harness'

const askLimits = (free: string) =>
  `It stops at each prompt until you answer. Chat messages wait too. Each chat answer needs a permission there. What your own settings already allow, and ${free}, run without a prompt.`
/** The words for the permission modes, and the limits of each one per harness. The terminal client uses the same words. */
export const PERMISSION_MODES: Record<string, { label: string; limits: Record<SupervisorProvider, string> }> = {
  unattended: {
    label: 'Work without asking',
    limits: {
      'claude-code': 'It can use Mail, git, GitHub and its own checkout. Read-only commands also run. Everything else is refused, without a question. It does not load your own Claude settings, plugins or skills. This is not a security barrier: an allowed git or gh command can start other programs.',
      'codex-cli': 'It can use Mail, GitHub and its own checkout, and it can reach the network. It cannot commit, stage changes or create a branch; it hands code changes to a builder.',
    },
  },
  ask: { label: 'Ask in the terminal', limits: { 'claude-code': askLimits('reads in its checkout'), 'codex-cli': askLimits('commands that only read') } },
  full_access: { label: 'Full access', limits: { 'claude-code': 'Nothing is refused.', 'codex-cli': 'Nothing is refused.' } },
}
export const modeOf = (session: SupervisorSession) => session.permission_mode ?? 'ask'
export const modeLabel = (mode: string) => Object.hasOwn(PERMISSION_MODES, mode) ? PERMISSION_MODES[mode].label : 'Unknown mode'

/** The session is over: it was stopped, it was lost, or it never started. */
export const hasEnded = ({ state }: SupervisorSession) => state === 'stopped' || state === 'lost' || state === 'failed'

export type Look = { label: string; tone: 'ok' | 'info' | 'warn' | 'mute' | 'bad' }
/** The badge of a session. A running session that waits for input shows that instead. */
export function lookOf(session: SupervisorSession, waiting: boolean): Look {
  if (session.state === 'running') return waiting ? { label: 'Waiting for input', tone: 'warn' } : { label: 'Running', tone: 'ok' }
  switch (session.state) {
    case 'starting': return { label: 'Starting', tone: 'info' }
    case 'stopping': return { label: 'Stopping', tone: 'mute' }
    case 'stopped': return { label: 'Stopped', tone: 'mute' }
    case 'lost': return { label: 'Lost', tone: 'bad' }
    case 'failed': return { label: 'Launch failed', tone: 'bad' }
    default: return { label: 'Unknown state', tone: 'mute' }
  }
}

/** One row of `GET /supervisor-sessions/teams`: the Supervisor of one team, as far as every signed-in person reads it. */
export interface TeamSupervisor {
  preset_id: number
  team_name: string
  supervisor_name: string
  is_default: boolean
  external: boolean
  status: 'healthy' | 'late' | 'absent'
  checked_at: string | null
  next_check_at: string | null
  /** A launch by this person for this team is refused: another Supervisor has it. */
  taken: boolean
}
export interface TeamSupervisors { checked_at: string; teams: TeamSupervisor[] }
