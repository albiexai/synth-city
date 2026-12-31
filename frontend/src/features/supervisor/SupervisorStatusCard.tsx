import type { ReactNode } from 'react'
import { Play, RotateCcw, Square } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { hasEnded, lookOf, modeLabel, modeOf, providerLabel, servingFact, type RestartMode, type SupervisorSession } from './types'


const TONES = {
  ok: 'text-success', info: 'text-info', warn: 'text-[hsl(36_92%_32%)] dark:text-warning', mute: 'text-muted-foreground', bad: 'text-destructive',
} as const

export function StateBadge({ session, waiting }: { session: SupervisorSession; waiting: boolean }) {
  const { label, tone } = lookOf(session, waiting)
  return (
    <span className={cn('inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border border-current px-2.5 py-0.5 text-xs font-semibold', TONES[tone])}>
      <span aria-hidden="true" className="size-[7px] rounded-full bg-current" />{label}
    </span>
  )
}

const when = (iso: string | null) => {
  const time = iso === null ? NaN : Date.parse(iso)
  return Number.isNaN(time) ? 'Not started' : new Date(time).toLocaleString()
}

const SENTENCES: Record<string, string> = {
  stopped: 'This Supervisor is stopped. Resume it, or start a fresh conversation.',
  lost: 'The pane was lost. Restart it with the same settings.',
  failed: 'The launch did not finish. Restart it with the same settings.',
}
const LAUNCH_AGAIN: Record<string, string> = {
  stopped: 'This Supervisor is stopped. Its recorded settings can no longer be used; launch again.',
  lost: 'The pane was lost; launch again.',
  failed: 'The launch did not finish; launch again.',
}

export interface StatusActions {
  stop: () => void
  restart: (mode: RestartMode) => void
  /** Open the launch form, filled in with the settings of this session. */
  launchOther: () => void
}

/** The status of one Supervisor: its badge, its facts and, for its owner, the lifecycle controls. */
export function SupervisorStatusCard({ session, teamNames, waiting, name, mine, busy, actions, notice, stoppedBy }: {
  session: SupervisorSession; teamNames: ReadonlyMap<number, string>; waiting: boolean; name: string; mine: boolean; busy: boolean
  actions?: StatusActions
  notice?: ReactNode
  /** The admin who stopped it, if the page knows the name. */
  stoppedBy?: string
}) {
  const owner = mine && session.my_role === 'type'
  const button = (label: string, icon: ReactNode, onClick: () => void, primary = false) => (
    <Button type="button" variant={primary ? 'default' : 'outline'} disabled={busy} onClick={onClick}>{icon}{label}</Button>
  )
  const running = session.state === 'running'
  const ended = hasEnded(session)
  const stopper = stoppedBy ? `${stoppedBy}, an admin,` : 'An admin'
  const plain = (ended && owner && !session.can_restart ? LAUNCH_AGAIN : SENTENCES)[session.state]
  const sentence = session.stopped_by_admin_id == null ? plain
    : plain?.replace('This Supervisor is stopped.', `${stopper} stopped this Supervisor.`)
  const startFresh = actions && button('Start fresh', <Play className="mr-2 size-4" />, () => actions.restart('plain'))
  const controls = !owner || !actions ? null
    : running ? <>{button('Restart', <RotateCcw className="mr-2 size-4" />, () => actions.restart('resume'))}{button('Stop', <Square className="mr-2 size-4" />, actions.stop)}</>
      : !ended ? null
        : !session.can_restart ? button('Launch with other settings', <Play className="mr-2 size-4" />, actions.launchOther, true)
          : session.state === 'stopped' ? <>{button('Resume', <RotateCcw className="mr-2 size-4" />, () => actions.restart('resume'), true)}{startFresh}</>
            : <>{button('Restart', <RotateCcw className="mr-2 size-4" />, () => actions.restart(session.can_resume ? 'resume' : 'plain'), true)}{session.can_resume && startFresh}</>
  const teamFact = servingFact(session, teamNames)
  const facts: [string, ReactNode][] = [
    ['Harness', providerLabel(session.provider)],
    ['Model', session.model ?? 'Harness default'],
    ['When it needs permission', modeLabel(modeOf(session))],
    [session.state === 'failed' ? 'Tried' : 'Started', when(session.started_at ?? session.created_at)],
    ['Owner', owner ? 'You' : 'Another user'],
    [teamFact.label, <span className="rounded-md border bg-muted/60 px-2 text-sm">{teamFact.value}</span>],
  ]
  return (
    <section aria-label={`Supervisor status: ${name}`} className="space-y-3 rounded-lg border bg-card p-4 md:p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-lg font-semibold">{name}</h2>
            <StateBadge session={session} waiting={waiting} />
          </div>
          {sentence && <p className="text-sm text-muted-foreground">{sentence}</p>}
        </div>
        {controls && <div className="flex flex-wrap gap-2">{controls}</div>}
      </div>
      {notice}
      <dl className="grid grid-cols-2 gap-x-8 gap-y-2.5 md:grid-cols-[repeat(auto-fit,minmax(150px,max-content))]">
        {facts.map(([term, value]) => (
          <div key={term} className="flex min-w-0 flex-col gap-0.5">
            <dt className="text-xs text-muted-foreground">{term}</dt>
            <dd className="break-words font-medium">{value}</dd>
          </div>
        ))}
      </dl>
    </section>
  )
}
