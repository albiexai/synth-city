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
  state: SupervisorState | string
  created_at: string
  started_at: string | null
  ended_at: string | null
  end_reason: string | null
  /** What the caller may do in the terminal: the owner types, a watcher only watches. */
  my_role: 'type' | 'watch'
  /** Hints for the owner. The restart itself checks again and can still refuse. */
  can_restart: boolean
  can_resume: boolean
}

export interface SupervisorSessionDetail extends SupervisorSession {
  waiting_input: { reason: string; since: string } | null
}

export interface SupervisorLaunchRequest {
  preset_id: number
  scope_id: number
  provider: SupervisorProvider
  model?: string | null
  effort?: string | null
  confirm_external_stopped?: boolean
}

export interface SupervisorLaunchOptions {
  default_model: string | null
  default_effort: string | null
  team_models: { model: string; slot_names: string[]; selectable: boolean }[]
}

export type RestartMode = 'resume' | 'plain'

export const PROVIDER_LABELS: Record<string, string> = { 'claude-code': 'Claude Code', 'codex-cli': 'Codex CLI' }
export const providerLabel = (provider: string) => PROVIDER_LABELS[provider] ?? 'Unknown harness'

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
