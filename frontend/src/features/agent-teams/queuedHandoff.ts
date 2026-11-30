import { parseServerTime } from '@/lib/serverTime'
import type { GithubWorkItem } from '@/types/agentTeams'

export function hasLiveQueuedHandoff(item: GithubWorkItem, now: number) {
  return item.handoff_state === 'queued' && item.handoff_target_slot_id != null
    && !!item.handoff_expires_at && parseServerTime(item.handoff_expires_at).getTime() > now
}

export function queuedHandoffAge(item: GithubWorkItem, now: number) {
  const elapsed = item.handoff_queued_at
    ? now - parseServerTime(item.handoff_queued_at).getTime()
    : NaN
  return Number.isFinite(elapsed) ? `${Math.max(0, Math.floor(elapsed / 60_000))} min ago` : 'Unavailable'
}
