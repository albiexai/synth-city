import { apiClient, apiErrorMessage } from '@/lib/api'

export interface SetupProposal {
  proposal_id: string
  status: 'open'
  setup_id: null
  actor_id: number
  session_id: number
  source_team_id: number
  expires_in_seconds: number
  request: { repo_owner: string; repo_name: string; base_ref: string; repo_path: string | null;
    team_name: string | null; harness: string; builders: number }
}
type Identity = { device: number; inode: number }
export interface SetupPlan {
  format_version: number; owner_user_id: number; repo_owner: string; repo_name: string; repository_id: number
  checkout: { path: string; clone: boolean; existing: { fetch_origin: string; push_origin: string; folder: Identity; git_folder: Identity } | null }
  base_branch: string; base_commit: string
  dispatch_label: { name: string; create: boolean }; design_label: { name: string; create: boolean }
  team_name: string; harness: string; autonomy_enabled: boolean
  roster: { display_name: string; role: string }[]
  scope: Record<string, string | number | boolean>
  supervisor: { purpose: string; actor_id: number; session_id: number; source_team_id: number;
    expected_binding_version: number; expected_team_context_key: string }
  reused_records: Record<string, unknown>[]
  computer_changes: { kind: string; path: string }[]
}
type CheckStatus = 'ready' | 'repairable' | 'blocked' | 'unknown'
export interface SetupPreview {
  status: CheckStatus
  checks: Record<string, { status: CheckStatus; code: string; remedy: string }>
  deferred: string[]
  plan: SetupPlan | null
  plan_hash: string | null
}
export interface SetupState {
  setup_id: string; plan_hash: string; status: 'running' | 'completed' | 'failed' | 'interrupted'
  completed_steps: string[]; last_step: string; error_code: string | null
  team_id: number | null; leader_slot_id: number | null; scope_id: number | null; actor_id: number | null
}
type ProposalDecision = { proposal_id: string; status: 'open' | 'accepted' | 'declined'; setup_id?: string | null }
type SetupAcceptance = { setup_id: string; status: 'running' }

const ROOT = 'factory/setup-proposals'
const path = (id: string) => `${ROOT}/${encodeURIComponent(id)}`
export const listSetupProposals = (signal?: AbortSignal) => apiClient<SetupProposal[]>(ROOT, { signal })
export const previewSetupProposal = (id: string, signal?: AbortSignal) => apiClient<SetupPreview>(`${path(id)}/preview`, { method: 'POST', signal })
export const approveSetupProposal = (id: string, hash: string) => apiClient<SetupAcceptance>(`${path(id)}/approve`, {
  method: 'POST', body: JSON.stringify({ plan_hash: hash }),
})
export const declineSetupProposal = (id: string) => apiClient<ProposalDecision>(`${path(id)}/decline`, { method: 'POST' })
export const readSetupProposal = (id: string) => apiClient<ProposalDecision>(path(id))
export const readSetupState = (id: string, signal?: AbortSignal) => apiClient<SetupState>(`factory/setups/${encodeURIComponent(id)}`, { signal })

export const UNKNOWN_SETUP_ERROR = 'The factory could not confirm the request. Review its current state.'
export function setupErrorText(code: string | null) {
  const message = code === null ? null : apiErrorMessage({ detail: code })
  return typeof message === 'string' && message !== code ? message : UNKNOWN_SETUP_ERROR
}
