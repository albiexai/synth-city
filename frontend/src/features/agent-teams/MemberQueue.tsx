import { Link } from 'react-router-dom'

import { anchor } from '@/features/factory/components/styles'
import { useObservation, type ReadState } from '@/features/factory/reads'
import type { WorkListResponse } from '@/types/factory'

const NEXT_SHOWN = 3
const STATE_WORD: Record<string, string> = { dispatched: 'working', verifying: 'verifying' }

/** The same note as in Work: the order is a forecast, not a promise. */
export const QUEUE_NOTE = 'Expected order, recomputed on each poll. Relabelling, priority changes and a free builder can change it.'

const workUrl = (teamId: number, slotId: number, category: 'queued' | 'active') =>
  `factory/work-items?team_id=${teamId}&owner_slot_id=${slotId}&category=${category}&limit=${category === 'queued' ? NEXT_SHOWN : 2}`
// The link goes to the Work page with the same filters as the read, so its order is the card's order. Without
// campaign_id=all, Work adds the team's live campaign and can hide items that the card counted (review 1265).
const workLink = (teamId: number, slotId: number, category: 'queued' | 'active') =>
  `/work?team_id=${teamId}&owner_slot_id=${slotId}&category=${category}&campaign_id=all`

type Read = ReadState<WorkListResponse>

/** A read that has not answered is not an empty one: only a successful read with no items may say "nothing". */
function Waiting({ read }: { read: Read }) {
  if (read.data) return null
  return <span className="text-muted-foreground">{read.error ? 'Queue unavailable' : 'Reading the queue…'}</span>
}

function Stale({ read }: { read: Read }) {
  return read.data && read.error ? <span className="text-muted-foreground"> (may be out of date)</span> : null
}

function Now({ read, teamId, slotId }: { read: Read; teamId: number; slotId: number }) {
  const first = read.data?.items[0]
  const more = read.data ? read.data.total - 1 : 0
  return (
    <p className="flex min-w-0 flex-wrap items-baseline gap-x-1">
      <span className="w-12 shrink-0 text-muted-foreground">Now:</span>
      <Waiting read={read} />
      {read.data && !first && <span className="text-muted-foreground">Nothing running</span>}
      {first && (
        <>
          <Link className={anchor} to={`/work/${first.item.id}`}>#{first.item.issue_number}</Link>
          <span className="min-w-0 truncate" title={first.item.issue_title}>{first.item.issue_title}</span>
          <span className="text-muted-foreground">({STATE_WORD[first.item.dispatch_status] ?? first.item.dispatch_status})</span>
        </>
      )}
      {more > 0 && (
        <Link className={anchor} to={workLink(teamId, slotId, 'active')}>and {more} more running ›</Link>
      )}
      <Stale read={read} />
    </p>
  )
}

function Next({ read, teamId, slotId }: { read: Read; teamId: number; slotId: number }) {
  const items = read.data?.items ?? []
  const more = read.data ? read.data.total - items.length : 0
  return (
    <p className="flex min-w-0 flex-wrap items-baseline gap-x-1">
      <span className="w-12 shrink-0 text-muted-foreground">Next:</span>
      <Waiting read={read} />
      {read.data && items.length === 0 && <span className="text-muted-foreground">Nothing queued</span>}
      {items.map((work, index) => (
        <span key={work.item.id} className="inline-flex items-baseline gap-1">
          {index > 0 && <span aria-hidden="true" className="text-muted-foreground">·</span>}
          <Link className={anchor} to={`/work/${work.item.id}`} title={work.item.issue_title}>#{work.item.issue_number}</Link>
        </span>
      ))}
      {more > 0 && <Link className={anchor} to={workLink(teamId, slotId, 'queued')}>and {more} more ›</Link>}
      <Stale read={read} />
    </p>
  )
}

/**
 * #1413: the item a member runs now and the first queued items, on the member's card. Both lines use the same read as
 * Work's Owner filter, so the order on the card is the order in Work. A disabled member reads nothing.
 */
export function MemberQueue({ teamId, slotId, name, enabled }: { teamId: number; slotId: number; name: string; enabled: boolean }) {
  const active = useObservation<WorkListResponse>(enabled ? workUrl(teamId, slotId, 'active') : null)
  const queued = useObservation<WorkListResponse>(enabled ? workUrl(teamId, slotId, 'queued') : null)
  if (!enabled) return null
  return (
    <div role="group" aria-label={`Queue of ${name}`} className="space-y-0.5 border-t px-3 py-1.5 text-sm">
      <Now read={active} teamId={teamId} slotId={slotId} />
      <Next read={queued} teamId={teamId} slotId={slotId} />
    </div>
  )
}
