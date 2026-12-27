import { ApiHttpError, apiClient } from '@/lib/api'
import type { ChatCode, ChatLink, SupervisorChoice } from './types'

export const CHAT_LINKS = 'conversation/links'
export const CHAT_CHANNELS = 'conversation/channels'

export const listChatLinks = () => apiClient<ChatLink[]>(CHAT_LINKS)

/** A one-time code. The server shows it only in this answer: keep it in the state of the dialog and nowhere else. */
export function createChatCode(channel: string, actorId: number | null): Promise<ChatCode> {
  const body = actorId === null ? { channel } : { channel, actor_id: actorId }
  return apiClient<ChatCode>('conversation/link-codes', { method: 'POST', body: JSON.stringify(body) })
}

export async function removeChatLink(id: number): Promise<void> {
  await apiClient(`${CHAT_LINKS}/${id}`, { method: 'DELETE' })
}

/** The Supervisors to choose from, when the server refused a code because the person has more than one. */
export function supervisorChoices(error: unknown): SupervisorChoice[] | null {
  if (!(error instanceof ApiHttpError) || error.code !== 'conversation_choose_supervisor') return null
  return (error.detail as unknown as { supervisors: SupervisorChoice[] }).supervisors
}
