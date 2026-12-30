import { createContext, useContext, type ReactNode } from 'react'
import { Link } from 'react-router-dom'

import { anchor } from '@/features/factory/components/styles'
import { useObservation } from '@/features/factory/reads'
import type { WorkListResponse, WorkProjection } from '@/types/factory'

const NEXT_SHOWN = 3
const STATE_WORD: Record<string, string> = { dispatched: 'working', verifying: 'verifying' }
/**
 * The server sorts a status-ordered list by this rank (BOARD_STATUS_ORDER in factory_projection_service.py) and keeps
 * "open" to everything not finished. A page that ends inside one of these categories can miss rows of that category.
 */
const RUNNING_OR_EARLIER = new Set(['attention', 'review', 'active'])

/** The same note as in Work: the order is a forecast, not a promise. */
export const QUEUE_NOTE = 'Expected order, recomputed on each poll. Relabelling, priority changes and a free builder can change it.'

// The link goes to the Work page with the same filters as the card, so its order is the card's order. Without
// campaign_id=all, Work adds the team's live campaign and can hide items that the card counted (review 1265).
const workLink = (teamId: number, slotId: number, category: 'queued' | 'active') =>
  `/work?team_id=${teamId}&owner_slot_id=${slotId}&category=${category}&campaign_id=all`

type TeamRead = { data: WorkListResponse | null; failed: boolean }
const QueueContext = createContext<TeamRead | null>(null)

/**
 * #1413: the whole team page reads its work in ONE request: the open items, in status order, first page. The server
 * admits few factory reads at a time, so a request for each member overran it (HTTP 429). Every card reads its lines
 * from this one answer.
 */
export function MemberQueues({ teamId, children }: { teamId: number; children: ReactNode }) {
  const read = useObservation<WorkListResponse>(`factory/work-items?team_id=${teamId}&category=open&sort=status&limit=100`)
  return <QueueContext.Provider value={{ data: read.data, failed: read.error !== null }}>{children}</QueueContext.Provider>
}

/** What one answer proves. A page that has more rows proves only the categories that sort before its last row. */
function readAnswer(data: WorkListResponse) {
  const last = data.items[data.items.length - 1]
  const complete = !data.has_more
  return { complete, runningComplete: complete || (last !== undefined && !RUNNING_OR_EARLIER.has(last.category)) }
}

// The server's order for one owner's queue: per repository, by position (_owner_queue_positions). A queued item
// without a position is held: it comes after all the others, in the order in which it arrives.
const isHeld = (work: WorkProjection) => work.owner_queue_position == null
const queueOrder = (a: WorkProjection, b: WorkProjection) =>
  isHeld(a) || isHeld(b) ? Number(isHeld(a)) - Number(isHeld(b)) :
  a.repository.scope_id - b.repository.scope_id || (a.owner_queue_position ?? 0) - (b.owner_queue_position ?? 0)

const Incomplete = ({ to }: { to: string }) => <Link className={anchor} to={to}>Queue incomplete: open in Work ›</Link>

function Now({ read, teamId, slotId }: { read: TeamRead; teamId: number; slotId: number }) {
  const label = <span className="text-muted-foreground">Now:</span>
  if (!read.data) return <span className="flex min-w-0 max-w-full flex-wrap gap-x-1">{label}<span className="text-muted-foreground">{read.failed ? 'Queue unavailable' : 'Reading the queue…'}</span></span>
  const { runningComplete } = readAnswer(read.data)
  const mine = read.data.items.filter((work) => work.category === 'active' && work.owner?.slot_id === slotId)
  const first = mine[0]
  return (
    <span className="flex min-w-0 max-w-full flex-wrap items-baseline gap-x-1">
      {label}
      {first && (
        <>
          <Link className={anchor} to={`/work/${first.item.id}`}>#{first.item.issue_number}</Link>
          <span className="min-w-0 max-w-full truncate" title={first.item.issue_title}>{first.item.issue_title}</span>
          <span className="text-muted-foreground">({STATE_WORD[first.item.dispatch_status] ?? first.item.dispatch_status})</span>
        </>
      )}
      {!first && runningComplete && <span className="text-muted-foreground">Nothing running</span>}
      {runningComplete && mine.length > 1 && <Link className={anchor} to={workLink(teamId, slotId, 'active')}>and {mine.length - 1} more running ›</Link>}
      {!runningComplete && <Incomplete to={workLink(teamId, slotId, 'active')} />}
      {read.failed && <span className="text-muted-foreground"> (may be out of date)</span>}
    </span>
  )
}

function Next({ read, teamId, slotId }: { read: TeamRead; teamId: number; slotId: number }) {
  const label = <span className="text-muted-foreground">Next:</span>
  if (!read.data) return <span className="flex min-w-0 max-w-full flex-wrap gap-x-1">{label}<span className="text-muted-foreground">{read.failed ? 'Queue unavailable' : 'Reading the queue…'}</span></span>
  if (!readAnswer(read.data).complete) {
    // The page ended before the list did: what is visible of this queue may not be its first items.
    return <span className="flex min-w-0 max-w-full flex-wrap gap-x-1">{label}<Incomplete to={workLink(teamId, slotId, 'queued')} /></span>
  }
  const queued = read.data.items
    .filter((work) => work.category === 'queued' && work.owner?.slot_id === slotId)
    .sort(queueOrder)
  const shown = queued.slice(0, NEXT_SHOWN)
  const held = shown.filter(isHeld)
  // The last group of the line carries the count of the rest.
  const group = (heading: ReactNode, items: WorkProjection[], empty: string, last: boolean) => (
    <span className="flex min-w-0 max-w-full flex-wrap items-baseline gap-x-1">
      {heading}
      {items.length === 0 && <span className="text-muted-foreground">{empty}</span>}
      {items.map((work, index) => (
        <span key={work.item.id} className="inline-flex items-baseline gap-1">
          {index > 0 && <span aria-hidden="true" className="text-muted-foreground">·</span>}
          <Link className={anchor} to={`/work/${work.item.id}`} title={work.item.issue_title}>#{work.item.issue_number}</Link>
        </span>
      ))}
      {last && queued.length > shown.length && <Link className={anchor} to={workLink(teamId, slotId, 'queued')}>and {queued.length - shown.length} more ›</Link>}
      {last && read.failed && <span className="text-muted-foreground"> (may be out of date)</span>}
    </span>
  )
  if (!held.length) return group(label, shown, 'Nothing queued', true)
  // A held item is never "Next": it has its own group.
  const ready = group(label, shown.filter((work) => !isHeld(work)), 'Nothing ready', false)
  return <>{ready}{group(<span className="text-muted-foreground">Held:</span>, held, '', true)}</>
}

/**
 * The item a member runs now and the first queued items, on one line beside the member's name. The order is the order
 * of Work's Owner filter. A disabled member shows nothing, and a line that the answer cannot prove says so.
 */
export function MemberQueue({ teamId, slotId, name, enabled }: { teamId: number; slotId: number; name: string; enabled: boolean }) {
  const read = useContext(QueueContext)
  if (!enabled || !read) return null
  // An idle member takes one short phrase, so the line fits beside the name and adds no row height.
  const idle = read.data !== null && !read.failed && readAnswer(read.data).complete &&
    !read.data.items.some((work) => (work.category === 'active' || work.category === 'queued') && work.owner?.slot_id === slotId)
  return (
    <div role="group" aria-label={`Queue of ${name}`} className="flex min-w-0 max-w-full flex-wrap items-baseline gap-x-4 text-xs">
      {idle ? <span className="text-muted-foreground">Idle · Nothing queued</span> : (
        <>
          <Now read={read} teamId={teamId} slotId={slotId} />
          <Next read={read} teamId={teamId} slotId={slotId} />
        </>
      )}
    </div>
  )
}
