import { ApiHttpError, apiClient, apiErrorMessage, buildEndpoint, notifyApiWrite, type ApiError } from '@/lib/api'
import { API_BASE_URL } from '@/lib/constants'
import { credentialHeaders, type DirectorCredential, storedCredential } from '@/lib/authHeaders'
import type { AgentProviderId } from '@/types/providers'
import type {
  BridgeAttachment,
  BridgeAttachmentDeleteResponse,
  BridgeAttachmentListResponse,
  BridgeAttachmentPasteRequest,
  BridgeAttachmentPasteResponse,
  CCSessionsResponse,
  CCPreviewResponse,
  CCTokenResponse,
  CodexLaunchOptionsResponse,
  SpawnSessionRequest,
  SpawnSessionResponse,
  KillSessionResponse,
  MailWakeAttemptsResponse,
} from './types'

const BASE = 'agent-bridge'

// #2202, #2089 (Supervisor decision, Mail 51883): an attachment request carries its terminal ticket, the credential of
// these routes. Upload and delete carry the ticket only. Paste is a terminal write, which is admin-only, so it also
// carries the one Director credential this tab holds (the session first, else the key, never both), added by the standard
// credential helper; the backend checks both.
async function attachmentRequest<T>(
  endpoint: string,
  target: string,
  options: RequestInit = {},
): Promise<T> {
  const { token } = await fetchTerminalToken(target, 'attachment')
  const headers = new Headers(options.headers)
  headers.set('X-Synth-City-Terminal-Token', token)
  const response = await fetch(`${API_BASE_URL}${endpoint}`, {
    ...options,
    headers,
  })

  if (!response.ok) {
    const error: ApiError = await response.json().catch(() => ({
      message: `HTTP ${response.status}: ${response.statusText}`,
    }))
    throw new ApiHttpError(apiErrorMessage(error), response.status)
  }

  notifyApiWrite(options.method)
  return response.json()
}

export async function fetchCCSessions(provider?: AgentProviderId): Promise<CCSessionsResponse> {
  return apiClient<CCSessionsResponse>(buildEndpoint(BASE + '/sessions', { provider }))
}

export async function fetchMailWakeAttempts(memberId: number): Promise<MailWakeAttemptsResponse> {
  const credential = storedCredential()
  if (!credential) throw new Error('Operator token required')
  return apiClient<MailWakeAttemptsResponse>(buildEndpoint('agent-mail/wake-attempts', {
    member_id: memberId,
    limit: 10,
  }), {
    headers: credentialHeaders(credential),
  })
}

export async function updateMailWakeParticipation(
  sessionId: number | string,
  wakeEnabled: boolean,
  reason: string
): Promise<void> {
  const credential = storedCredential()
  if (!credential) throw new Error('Operator token required')
  await apiClient(buildEndpoint(`agent-mail/sessions/${encodeURIComponent(sessionId)}/wake-participation`), {
    method: 'PATCH',
    headers: credentialHeaders(credential),
    body: JSON.stringify({ wake_enabled: wakeEnabled, reason }),
  })
}

export async function fetchSessionPreview(target: string): Promise<CCPreviewResponse> {
  return apiClient<CCPreviewResponse>(`${BASE}/sessions/${encodeURIComponent(target)}/preview`)
}

export async function fetchTerminalToken(
  target: string,
  purpose: 'readonly' | 'interactive' | 'attachment',
  credential?: DirectorCredential,
): Promise<CCTokenResponse> {
  // An interactive ticket is asked for with the Director credential: the one given, else the session or stored key.
  // With neither, an empty key is sent as before, and the backend refuses it.
  return apiClient<CCTokenResponse>(buildEndpoint(BASE + '/token', { target, purpose }), {
    headers: purpose === 'interactive'
      ? credentialHeaders(credential ?? storedCredential() ?? { kind: 'key', token: '' })
      : undefined,
  })
}

export function buildTerminalWsUrl(target: string, mode: 'readonly' | 'interactive' = 'readonly'): string {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  const host = window.location.host
  return `${protocol}//${host}/api/v1/${BASE}/sessions/${encodeURIComponent(target)}/terminal?mode=${mode}`
}

export async function spawnSession(request: SpawnSessionRequest, credential: DirectorCredential): Promise<SpawnSessionResponse> {
  return apiClient<SpawnSessionResponse>(BASE + '/sessions', {
    method: 'POST',
    headers: credentialHeaders(credential),
    body: JSON.stringify(request),
  })
}

export async function fetchCodexLaunchOptions(): Promise<CodexLaunchOptionsResponse> {
  return apiClient<CodexLaunchOptionsResponse>('providers/codex-cli/launch-options')
}

export async function killSession(target: string, credential: DirectorCredential, cleanupWorktree: boolean = false): Promise<KillSessionResponse> {
  const params = cleanupWorktree ? '?cleanup_worktree=true' : ''
  return apiClient<KillSessionResponse>(`${BASE}/sessions/${encodeURIComponent(target)}${params}`, {
    method: 'DELETE',
    headers: credentialHeaders(credential),
  })
}

export async function uploadBridgeAttachment(
  target: string,
  file: File
): Promise<BridgeAttachment> {
  const form = new FormData()
  form.append('file', file)
  form.append('created_by', 'deck-ui')
  return attachmentRequest<BridgeAttachment>(
    `${BASE}/sessions/${encodeURIComponent(target)}/attachments`,
    target,
    {
      method: 'POST',
      body: form,
    },
  )
}

export async function listBridgeAttachments(target: string): Promise<BridgeAttachmentListResponse> {
  return attachmentRequest<BridgeAttachmentListResponse>(
    `${BASE}/sessions/${encodeURIComponent(target)}/attachments`,
    target,
  )
}

export async function pasteBridgeAttachment(
  target: string,
  attachmentId: number,
  request: BridgeAttachmentPasteRequest
): Promise<BridgeAttachmentPasteResponse> {
  const credential = storedCredential()
  if (!credential) throw new Error('Operator token required to paste into a session')
  return attachmentRequest<BridgeAttachmentPasteResponse>(
    `${BASE}/sessions/${encodeURIComponent(target)}/attachments/${attachmentId}/paste`,
    target,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...credentialHeaders(credential),
      },
      body: JSON.stringify(request),
    },
  )
}

export async function deleteBridgeAttachment(
  target: string,
  attachmentId: number
): Promise<BridgeAttachmentDeleteResponse> {
  return attachmentRequest<BridgeAttachmentDeleteResponse>(
    `${BASE}/sessions/${encodeURIComponent(target)}/attachments/${attachmentId}`,
    target,
    { method: 'DELETE' },
  )
}
