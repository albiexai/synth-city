import { formatServerTime } from '@/lib/serverTime'
import type { GithubWorkItem } from '@/types/agentTeams'
import { queuedHandoffAge } from './queuedHandoff'

export function QueuedHandoffDetails({ item, now, targetName }: { item: GithubWorkItem; now: number; targetName?: string }) {
  const age = queuedHandoffAge(item, now)
  return (
    <dl className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
      <div className="min-w-0"><dt className="text-muted-foreground">Target</dt><dd className="wrap-anywhere">{targetName ?? `Slot ${item.handoff_target_slot_id}`}</dd></div>
      <div><dt className="text-muted-foreground">Queued</dt><dd>{age}</dd></div>
      {item.handoff_expires_at && (
        <div><dt className="text-muted-foreground">Expires</dt><dd>{formatServerTime(item.handoff_expires_at, { dateStyle: 'medium', timeStyle: 'short' })}</dd></div>
      )}
    </dl>
  )
}
