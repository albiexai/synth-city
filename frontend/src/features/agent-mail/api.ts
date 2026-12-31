import { apiClient, buildEndpoint } from '@/lib/api'
import { credentialHeaders, type DirectorCredential, storedCredential } from '@/lib/authHeaders'
import { actorFetch } from './actorAuth'
import type { Permissions } from '@/features/auth/usePermissions'
import type {
  AgentMailInstallStatus,
  AgentMailSnippets,
  MailInboxResponse,
  MailMemberResponse,
  MailMemberUpdate,
  MailMessageCreate,
  MailMessageResponse,
  MailThreadResponse,
  TeamListResponse,
} from '@/types/agentMail'

export function fetchAgentMailAuthenticationStatus(): Promise<{ director_key_configured: boolean }> {
  return apiClient<{ director_key_configured: boolean }>('agent-mail/authentication-status')
}

export interface ExternalActor {
  id: number
  actor_key: string
  display_name: string
  kind: string
  created_at: string
  last_used_at: string | null
  revoked_at: string | null
}

export type ExternalActorAction = 'revoke' | 'rotate' | 'restore'
const externalActorsPath = 'external/agent-mail/actors'

export function fetchExternalActors(credential: DirectorCredential): Promise<ExternalActor[]> {
  return apiClient(externalActorsPath, {
    headers: credentialHeaders(credential),
    cache: 'no-store',
  })
}

export function changeExternalActor(
  actorId: number, action: ExternalActorAction, credential: DirectorCredential,
): Promise<ExternalActor | { actor: ExternalActor; token: string }> {
  return apiClient(`${externalActorsPath}/${actorId}/${action}`, {
    method: 'POST',
    headers: credentialHeaders(credential),
    cache: 'no-store',
  })
}

/**
 * Register an outside tool (v4.7 SI-A11). Only with the session of a person: with the emergency key the same route
 * replaces the token of an existing actor.
 */
export async function registerExternalActor(
  profile: Pick<ExternalActor, 'actor_key' | 'display_name' | 'kind'>, credential: DirectorCredential,
): Promise<{ actor: ExternalActor; token: string }> {
  if (credential.kind !== 'session') throw new Error('Registering an outside tool needs a session.')
  return apiClient(externalActorsPath, {
    method: 'POST',
    headers: credentialHeaders(credential),
    body: JSON.stringify({ ...profile, register_external: true }),
    cache: 'no-store',
  })
}

function directorReadHeaders(): Record<string, string> {
  const credential = storedCredential()
  return credential ? credentialHeaders(credential) : {}
}

export interface MaintainerMessage {
  id: number
  team_id: number
  team_name: string
  maintainer_name: string
  direction: 'to_supervisor' | 'to_maintainer'
  text: string
  created_at: string
  read_at: string | null
  urgent: boolean
}

export interface MaintainerMessagePage {
  messages: MaintainerMessage[]
  next_before: number | null
}

export function fetchMaintainerMessages(before: number | undefined, signal: AbortSignal): Promise<MaintainerMessagePage> {
  return apiClient(buildEndpoint('agent-mail/maintainer-messages', { before }), {
    headers: directorReadHeaders(), cache: 'no-store', signal,
  })
}

export function fetchAgentMailTeam(sync = true): Promise<TeamListResponse> {
  return apiClient<TeamListResponse>(buildEndpoint('agent-mail/team', { sync }), { headers: directorReadHeaders() })
}

export function updateAgentMailMember(
  memberId: number,
  update: MailMemberUpdate
): Promise<MailMemberResponse> {
  return apiClient<MailMemberResponse>(`agent-mail/members/${memberId}`, {
    method: 'PATCH',
    body: JSON.stringify(update),
  })
}

interface ExternalSendResponse {
  message: MailMessageResponse
  delivery_state: string
}

export const MAIL_TEAM_REASON = 'You can address agents only on teams you direct.'

export function canAddressMember(permissions: Permissions, member: MailMemberResponse | undefined) {
  if (permissions.role !== 'member') return permissions.canAct('any_user')
  return member?.team_preset_id != null && permissions.canAct('team_director', member.team_preset_id)
}

export function canAddressAudience(
  permissions: Permissions, type: string, id: string, members: MailMemberResponse[],
) {
  if (permissions.role !== 'member') return permissions.canAct('any_user')
  if (type === 'team_preset') return permissions.canAct('team_director', Number(id))
  if (type === 'member') return canAddressMember(permissions, members.find(member => member.id === Number(id)))
  const audience = members.filter(member => member.repo_id === id)
  return type === 'repository' && audience.length > 0
    && audience.every(member => canAddressMember(permissions, member))
}

export async function sendAgentMailMessage(
  message: MailMessageCreate,
  assertCanSend?: () => void,
): Promise<MailMessageResponse> {
  const payload = (message.payload ?? {}) as Record<string, unknown>
  const base = {
    recipient_member_id: message.recipient_member_id ?? undefined,
    subject: message.subject ?? undefined,
    body_markdown: message.body_markdown,
  }
  const routes: Record<string, { path: string; body: Record<string, unknown> }> = {
    message: { path: 'external/agent-mail/messages', body: base },
    broadcast: {
      path: 'external/agent-mail/broadcasts',
      body: {
        ...base,
        audience_type: message.audience_type ?? undefined,
        audience_id: message.audience_id ?? undefined,
      },
    },
    context_request: {
      path: 'external/agent-mail/context-requests',
      body: {
        ...base,
        why_needed: payload.why_needed ?? null,
        files_or_symbols: payload.files_or_symbols ?? [],
      },
    },
    handoff: {
      path: 'external/agent-mail/handoffs',
      body: { ...base, files: payload.files ?? [], next_steps: payload.next_steps ?? [] },
    },
  }
  const route = message.kind ? routes[message.kind] : undefined
  if (!route) {
    throw new Error(`The Synth City UI cannot send kind "${message.kind ?? 'unset'}"`)
  }
  const response = await actorFetch<ExternalSendResponse>(route.path, {
    method: 'POST',
    body: JSON.stringify(route.body),
  }, assertCanSend)
  return response.message
}

export function fetchAgentMailMessages(): Promise<MailMessageResponse[]> {
  return apiClient<MailMessageResponse[]>('agent-mail/messages', { headers: directorReadHeaders() })
}

export function fetchAgentMailThread(
  messageId: number,
  memberId?: number
): Promise<MailThreadResponse> {
  return apiClient<MailThreadResponse>(
    buildEndpoint(`agent-mail/messages/${messageId}/thread`, { member_id: memberId }),
    { headers: directorReadHeaders() }
  )
}

export function fetchAgentMailInbox(memberId: number, unreadOnly = false): Promise<MailInboxResponse> {
  return apiClient<MailInboxResponse>(
    buildEndpoint('agent-mail/agent/inbox', {
      member_id: memberId,
      unread_only: unreadOnly,
    })
  )
}

export function markAgentMailRead(messageId: number, memberId: number): Promise<{ ok: boolean }> {
  return apiClient<{ ok: boolean }>(`agent-mail/messages/${messageId}/read`, {
    method: 'POST',
    body: JSON.stringify({ member_id: memberId }),
  })
}

export function queueAgentMailInboxCheck(
  memberId: number
): Promise<{ ok: boolean; method?: string; target: string; prompt: string; turn_id?: string }> {
  const credential = storedCredential()
  if (!credential) return Promise.reject(new Error('Set the Director key in Teams before requesting a wake.'))
  return apiClient<{ ok: boolean; method?: string; target: string; prompt: string; turn_id?: string }>(
    `agent-mail/members/${memberId}/queue-inbox-check`,
    { method: 'POST', headers: credentialHeaders(credential) }
  )
}

export async function replyInAgentMailThread(
  rootId: number,
  bodyMarkdown: string,
  assertCanSend?: () => void,
): Promise<MailMessageResponse> {
  const response = await actorFetch<ExternalSendResponse>(
    `external/agent-mail/threads/${rootId}/replies`,
    { method: 'POST', body: JSON.stringify({ body_markdown: bodyMarkdown }) },
    assertCanSend,
  )
  return response.message
}

export async function ackAgentMailRequest(
  rootId: number,
  assertCanSend?: () => void,
): Promise<{ request_status: string }> {
  return actorFetch<{ request_status: string }>(
    `external/agent-mail/requests/${rootId}/actor-ack`,
    { method: 'POST' },
    assertCanSend,
  )
}

export function fetchAgentMailInstallStatus(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/status', { headers: directorReadHeaders() })
}

export function applyClaudeCodeAgentMailInstall(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/claude-code/apply', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function uninstallClaudeCodeAgentMail(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/claude-code/uninstall', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function applyCodexAgentMailInstall(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/codex/apply', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function uninstallCodexAgentMail(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/codex/uninstall', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function applyCopilotAgentMailInstall(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/copilot/apply', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function uninstallCopilotAgentMail(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/copilot/uninstall', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function applyOpenCodeAgentMailInstall(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/opencode/apply', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function uninstallOpenCodeAgentMail(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/opencode/uninstall', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function applyMuseAgentMailInstall(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/muse/apply', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function uninstallMuseAgentMail(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/muse/uninstall', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function applyAntigravityAgentMailInstall(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/antigravity/apply', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function uninstallAntigravityAgentMail(): Promise<AgentMailInstallStatus> {
  return apiClient<AgentMailInstallStatus>('agent-mail/install/antigravity/uninstall', {
    method: 'POST',
    body: JSON.stringify({ confirmed: true }),
  })
}

export function fetchAgentMailSnippets(): Promise<AgentMailSnippets> {
  return apiClient<AgentMailSnippets>('agent-mail/install/snippets', { headers: directorReadHeaders() })
}
