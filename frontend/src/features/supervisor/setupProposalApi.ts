import { apiClient, apiErrorMessage, apiFetch, errorFromResponse, notifyApiWrite } from '@/lib/api'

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
  resolvedPlanText: string | null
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
// The server plan can contain filesystem integers outside JavaScript's safe range.
// Format tokens from the validated JSON so the full plan retains their exact digits.
function resolvedPlanText(source: string): string | null {
  const tokens = source.match(/"(?:\\[\s\S]|[^"\\])*"|[{}[\],:]|[^\s{}[\],:"]+/g) ?? []
  let depth = 0
  let start = -1
  for (let index = 0; index < tokens.length; index++) {
    const token = tokens[index]
    if (depth === 1 && token.startsWith('"') && tokens[index + 1] === ':' && JSON.parse(token) === 'plan') {
      start = index + 2
    }
    if (token === '{' || token === '[') depth++
    else if (token === '}' || token === ']') depth--
  }
  if (tokens[start] !== '{') return null

  let text = ''
  let indent = 0
  const newline = () => '\n' + '  '.repeat(indent)
  for (let index = start; index < tokens.length; index++) {
    const token = tokens[index]
    switch (token) {
      case '{':
      case '[':
        text += token
        indent++
        if (tokens[index + 1] !== '}' && tokens[index + 1] !== ']') text += newline()
        break
      case '}':
      case ']':
        indent--
        if (tokens[index - 1] !== '{' && tokens[index - 1] !== '[') text += newline()
        text += token
        if (indent === 0) return text
        break
      case ',':
        text += ',' + newline()
        break
      case ':':
        text += ': '
        break
      default:
        text += token
    }
  }
  return null
}

export async function previewSetupProposal(id: string, signal?: AbortSignal): Promise<SetupPreview> {
  const endpoint = `${path(id)}/preview`
  const response = await apiFetch(endpoint, { method: 'POST', signal })
  if (!response.ok) throw await errorFromResponse(response)
  notifyApiWrite('POST', endpoint)
  if (response.status === 204) return { resolvedPlanText: null } as SetupPreview
  const source = await response.text()
  const preview = JSON.parse(source) as SetupPreview
  return { ...preview, resolvedPlanText: resolvedPlanText(source) }
}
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
