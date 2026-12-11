import { useState } from 'react'
import { Check, Copy } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import type { CheckFix, CheckResult } from '../types'

// A check id starts with its area. Related areas share one card.
const GROUPS: Record<string, string> = {
  git: 'Repositories and GitHub', github: 'Repositories and GitHub', scope: 'Repositories and GitHub',
  harness: 'Harnesses', layout: 'Layout', permissions: 'Permissions', services: 'Services', secrets: 'Secrets',
  resources: 'Resources', network: 'Network', platform: 'Platform', teams: 'Teams',
  users: 'Users and sign-in', signin: 'Users and sign-in',
}
const groupOf = (area: string) => GROUPS[area] ?? area.charAt(0).toUpperCase() + area.slice(1)
const RANK = { fail: 0, unknown: 1, warn: 2, pass: 3 } as const

function StateBadge({ row }: { row: CheckResult }) {
  const label = row.state === 'fail' ? `Fail · ${row.severity}` : row.state === 'warn' ? 'Warn' : row.state === 'unknown' ? 'Unknown' : 'Pass'
  const tone = row.state === 'fail' ? 'border-destructive text-destructive'
    : row.state === 'pass' ? 'border-success text-success'
      : row.state === 'warn' ? 'border-warning bg-warning/20 text-foreground' : 'border-border bg-muted text-muted-foreground'
  return <span className={cn('inline-flex w-fit shrink-0 self-start rounded border px-2 py-0.5 text-xs font-semibold', tone)}>{label}</span>
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 2000)
    } catch { /* The text stays visible, so it can be selected and copied by hand. */ }
  }
  return (
    <Button size="sm" variant="outline" onClick={copy} aria-label="Copy fix command">
      {copied ? <Check className="mr-1 h-3 w-3" /> : <Copy className="mr-1 h-3 w-3" />}{copied ? 'Copied' : 'Copy'}
    </Button>
  )
}

/** How the page lets a one-click fix run: `blocked` says why it cannot, or is null. */
export type FixActions = { open: (fix: CheckFix) => void; blocked: string | null }

function FixView({ fix, actions }: { fix: CheckFix; actions: FixActions }) {
  // #2229: a one-click fix opens its preview first. Without an action id it stays as plain text, like an info fix.
  if (fix.kind === 'action' && fix.action_id) {
    return (
      <div className="space-y-1">
        <p className="text-sm text-muted-foreground">{fix.text}</p>
        <Button size="sm" variant="outline" onClick={() => actions.open(fix)} disabled={actions.blocked !== null}>Preview fix</Button>
        {actions.blocked && <p className="text-xs text-muted-foreground">{actions.blocked}</p>}
      </div>
    )
  }
  if (fix.kind !== 'command') return <p className="text-sm text-muted-foreground">{fix.text}</p>
  return (
    <div className="flex items-start gap-2 rounded border bg-muted/50 p-2">
      <pre className="min-w-0 flex-1 overflow-x-auto whitespace-pre-wrap break-words font-mono text-xs">{fix.text}</pre>
      <CopyButton text={fix.text} />
    </div>
  )
}

function CheckRow({ row, onCheck, busy, actions }: { row: CheckResult; onCheck: () => void; busy: boolean; actions: FixActions }) {
  const evidence = Object.entries(row.evidence)
  return (
    <li className="grid gap-3 border-t p-4 first:border-t-0 md:grid-cols-[9rem_minmax(0,1fr)_minmax(0,1fr)]">
      <StateBadge row={row} />
      <div className="min-w-0 space-y-1">
        <p className="font-semibold">{row.summary}</p>
        <p className="break-words font-mono text-xs text-muted-foreground">{row.id}{row.subject && ` · ${row.subject}`}</p>
        {evidence.length > 0 && (
          <dl className="space-y-0.5 text-sm text-muted-foreground">
            {evidence.map(([key, value]) => <div key={key} className="break-words"><dt className="inline font-medium">{key}: </dt><dd className="inline">{value}</dd></div>)}
          </dl>
        )}
      </div>
      <div className="min-w-0 space-y-2">
        {row.fix && <FixView fix={row.fix} actions={actions} />}
        {row.state === 'unknown' && <Button size="sm" variant="outline" onClick={onCheck} disabled={busy}>Check again</Button>}
      </div>
    </li>
  )
}

export function ChecksByArea({ results, onCheck, busy, actions }: { results: CheckResult[]; onCheck: () => void; busy: boolean; actions: FixActions }) {
  const [showAll, setShowAll] = useState(false)
  const groups = new Map<string, CheckResult[]>()
  for (const row of results) groups.set(groupOf(row.area), [...(groups.get(groupOf(row.area)) ?? []), row])
  const worst = (rows: CheckResult[]) => Math.min(...rows.map(row => RANK[row.state]))
  const ordered = [...groups.entries()].sort(([, a], [, b]) => worst(a) - worst(b))
  const quiet = ordered.filter(([, rows]) => worst(rows) === RANK.pass)
  const shown = ordered.filter(([name]) => showAll || !quiet.some(([quietName]) => quietName === name))
  return (
    <div className="space-y-4">
      {shown.map(([name, rows]) => (
        <section key={name} aria-label={name} className="rounded-lg border bg-card">
          <header className="flex items-baseline justify-between gap-2 p-4">
            <h3 className="font-semibold">{name}</h3>
            <span className="text-xs text-muted-foreground">{rows.length} {rows.length === 1 ? 'check' : 'checks'}</span>
          </header>
          <ul>{[...rows].sort((a, b) => RANK[a.state] - RANK[b.state]).map(row => <CheckRow key={`${row.id}@${row.subject ?? ''}`} row={row} onCheck={onCheck} busy={busy} actions={actions} />)}</ul>
        </section>
      ))}
      {quiet.length > 0 && !showAll && (
        <p className="text-sm text-muted-foreground">
          {quiet.length} more {quiet.length === 1 ? 'area passes' : 'areas pass'}: {quiet.map(([name]) => name).join(', ')}.{' '}
          <button className="underline underline-offset-2 hover:text-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring" onClick={() => setShowAll(true)}>Show all</button>
        </p>
      )}
    </div>
  )
}
