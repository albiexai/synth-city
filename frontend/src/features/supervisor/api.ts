import { apiClient, buildEndpoint } from '@/lib/api'
import type { BridgeAttachment } from '@/features/cc-bridge/types'
import type { RestartMode, SupervisorLaunchRequest, SupervisorSession, SupervisorSessionDetail } from './types'

const ROOT = 'supervisor-sessions'
const post = (body?: unknown): RequestInit => ({ method: 'POST', body: body === undefined ? undefined : JSON.stringify(body) })

/** Own sessions first in the server's order, then the ones the caller may watch. */
export function listSupervisorSessions(): Promise<SupervisorSession[]> {
  return apiClient<SupervisorSession[]>(ROOT)
}

export function getSupervisorSession(id: number): Promise<SupervisorSessionDetail> {
  return apiClient<SupervisorSessionDetail>(`${ROOT}/${id}`)
}

export function launchSupervisor(request: SupervisorLaunchRequest): Promise<SupervisorSession> {
  return apiClient<SupervisorSession>(ROOT, post(request))
}

export function stopSupervisor(id: number): Promise<SupervisorSession> {
  return apiClient<SupervisorSession>(`${ROOT}/${id}/stop`, post())
}

export function restartSupervisor(id: number, mode: RestartMode): Promise<SupervisorSession> {
  return apiClient<SupervisorSession>(`${ROOT}/${id}/restart`, post({ mode }))
}

export type SupervisorTerminalPurpose = 'watch' | 'type'

export function fetchSupervisorTicket(id: number, purpose: SupervisorTerminalPurpose): Promise<{ token: string; connection_id?: string }> {
  return apiClient(buildEndpoint(`${ROOT}/${id}/terminal-ticket`, { purpose }))
}

export type SupervisorAttachment = Pick<BridgeAttachment, 'id' | 'original_filename'>
const attachmentsPath = (id: number) => `${ROOT}/${id}/attachments`

export async function listSupervisorAttachments(id: number, signal?: AbortSignal): Promise<SupervisorAttachment[]> {
  const result = await apiClient<{ attachments: SupervisorAttachment[] }>(attachmentsPath(id), { signal })
  return result.attachments
}

export function uploadSupervisorAttachment(id: number, file: File): Promise<SupervisorAttachment> {
  const form = new FormData()
  form.append('file', file)
  return apiClient(attachmentsPath(id), { method: 'POST', body: form })
}

export async function deleteSupervisorAttachment(id: number, attachmentId: number): Promise<void> {
  await apiClient(`${attachmentsPath(id)}/${attachmentId}`, { method: 'DELETE' })
}

export async function pasteSupervisorAttachment(id: number, attachmentId: number, connectionId: string, submit: boolean): Promise<void> {
  await apiClient(`${attachmentsPath(id)}/${attachmentId}/paste`, post({ connection_id: connectionId, submit }))
}

export const UNOWNED_SUPERVISORS = 'external/agent-mail/actors/unowned-supervisors'

export async function assignSupervisorOwner(actorId: number, userId: number): Promise<void> {
  await apiClient(`external/agent-mail/actors/${actorId}/owner`, {
    method: 'PUT',
    body: JSON.stringify({ user_id: userId }),
  })
}

/** `sizes=1`: this page follows the size of the pane (#3563). */
export function supervisorTerminalUrl(id: number, purpose: SupervisorTerminalPurpose = 'watch'): string {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${window.location.host}/api/v1/${buildEndpoint(`${ROOT}/${id}/terminal`, { purpose, sizes: '1' })}`
}
