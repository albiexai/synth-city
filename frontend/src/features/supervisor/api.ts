import { apiClient } from '@/lib/api'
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
