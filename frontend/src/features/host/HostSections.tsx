import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { History, Spark } from './FreeSpaceChart'
import { memoryRows, responseRows, signOfLife, timeAway, tones, type At, type Chip, type Row } from './hostSections'
import type { HostReport } from './hostReport'

const TITLES: Record<string, string> = { Free: 'worst value', Highest: 'highest value', 'Timed out': 'share' }

function Status({ chip }: { chip: Chip }) {
  const { Icon, icon } = tones[chip.tone]
  return <div className="flex items-center gap-1 text-sm font-semibold"><Icon aria-hidden="true" className={`h-4 w-4 shrink-0 ${icon}`} />{chip.text}</div>
}

function MetricRow({ row, now, step, binned }: { row: Row; now: number; step: number; binned: boolean }) {
  const [open, setOpen] = useState(false)
  const scale = { limits: null, now, step }
  return <div role="group" aria-label={row.name} className="space-y-2 p-4">
    <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1">
      <div className="min-w-0"><div className="font-semibold">{row.name}</div><div className="break-words text-xs text-muted-foreground">{row.what}</div></div>
      <Status chip={row.chip} />
    </div>
    <div><div className="text-lg font-semibold tabular-nums">{row.value}</div><div className="text-xs text-muted-foreground">{row.note}</div></div>
    <Spark chart={row.chart} {...scale} />
    <Button variant="link" className="h-auto min-h-11 p-0 md:min-h-9" aria-label={`Details: ${row.name}`} aria-expanded={open} onClick={() => setOpen(value => !value)}>Details</Button>
    {open && <History title={`Last 48 hours${binned ? `: ${TITLES[row.column]} of each half hour` : ''}`}
      caption={row.name} column={row.column} chart={row.chart} {...scale} />}
  </div>
}

function Section({ id, title, hint, children }: { id: string; title: string; hint?: string; children: ReactNode }) {
  return <section className="min-w-0 space-y-2" aria-labelledby={id}>
    <div className="flex flex-wrap items-baseline gap-x-3"><h2 id={id} className="font-semibold">{title}</h2>
      {hint && <span className="text-xs text-muted-foreground">{hint}</span>}</div>
    {children}
  </section>
}

/** Memory, response, time away and the sign of life (#3723). `clock` is the time that the page shows values for. */
export function HostSections({ report, at, clock, step }: { report: HostReport; at: At; clock: number; step: number }) {
  const rows = (list: Row[]) => <Card className="divide-y">{list.map(row =>
    <MetricRow key={row.name} row={row} now={clock} step={step} binned={Boolean(report.step_seconds)} />)}</Card>
  const gaps = timeAway(report, clock)
  const sign = signOfLife(report, at)
  return <div className="grid items-start gap-5 lg:grid-cols-2">
    <Section id="host-memory" title="Memory">{rows(memoryRows(report, at))}</Section>
    <Section id="host-response" title="Response" hint="Recorded only: no warnings yet">{rows(responseRows(report, at))}</Section>
    <Section id="host-away" title="Time away" hint="Last 30 days, from 5 minutes">
      <Card className="p-4 text-sm">
        {!gaps ? <p>Not known.</p> : gaps.length === 0 ? <p>The factory was not away.</p>
          : <ul className="space-y-2">{gaps.map(gap => <li key={gap.id}><b>{gap.length}</b> · {gap.span} · {gap.cause}</li>)}</ul>}
        {(report.left_out?.gaps ?? 0) > 0 && <p className="mt-2 text-xs text-muted-foreground">The report has only the newest times away.</p>}
      </Card>
    </Section>
    <Section id="host-sign" title="Sign of life">
      <Card className="space-y-2 p-4">
        <Status chip={sign.chip} />
        <p className="text-sm text-muted-foreground">{sign.text}</p>
        {!sign.setUp && <Link to="/host/settings" className="inline-flex min-h-11 items-center text-sm text-primary underline md:min-h-9">Set up the sign of life</Link>}
      </Card>
    </Section>
  </div>
}
