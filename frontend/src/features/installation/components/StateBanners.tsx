import type { ReactNode } from 'react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { minutesSince } from '../api'
import type { InstallationChecks } from '../types'

const TONES = {
  info: 'border-info/40 bg-info/10',
  warning: 'border-warning/50 bg-warning/15',
  danger: 'border-destructive/40 bg-destructive/10',
} as const

function Banner({ tone, children, action }: { tone: keyof typeof TONES; children: ReactNode; action?: ReactNode }) {
  return (
    <div role="status" className={cn('space-y-2 rounded-md border p-3 text-sm text-foreground', TONES[tone])}>
      {children}
      {action}
    </div>
  )
}

/** One banner for each cache and layout state of the installation (installation-states mockup). */
export function StateBanners({ checks, onCheck, busy }: { checks: InstallationChecks; onCheck: () => void; busy: boolean }) {
  const { cache_state: cache, layout, results, checked_at: checkedAt } = checks
  const checkNow = <Button size="sm" variant="outline" onClick={onCheck} disabled={busy}>Check now</Button>
  const fromLayout = results.filter(row => row.evidence.layout !== undefined).length
  return (
    <div className="space-y-3">
      {cache === 'warming_up' && (
        <Banner tone="info">
          <strong>Checking the installation…</strong> First results in about a minute. Nothing is shown as passing until then.
        </Banner>
      )}
      {cache === 'stale' && (
        <Banner tone="warning" action={checkNow}>
          <strong>Results are {minutesSince(checkedAt) ?? 'many'} minutes old</strong>, so every check counts as unknown. The last run failed to finish.
        </Banner>
      )}
      {cache === 'never_stored' && (
        <Banner tone="danger" action={checkNow}>
          <strong>The checks have not run since the controller started.</strong>
          {layout.source === 'file' && <> /health reports installation_checks_unknown.</>}
        </Banner>
      )}
      {layout.source === 'derived' && (
        <Banner tone="info">
          <strong>Using a derived layout.</strong> Checks run and show here, but they do not affect /health. Add a layout file to make them count.
        </Banner>
      )}
      {layout.errors.length > 0 && (
        <Banner tone="danger">
          <p className="font-semibold">{layout.path ?? 'The layout'} has {layout.errors.length} {layout.errors.length === 1 ? 'error' : 'errors'}</p>
          <ul className="list-disc space-y-0.5 pl-5 font-mono text-xs">
            {layout.errors.map(error => <li key={error}>{error}</li>)}
          </ul>
          <p className="text-xs text-muted-foreground">
            {fromLayout} {fromLayout === 1 ? 'check is' : 'checks are'} unknown because of this. The other {results.length - fromLayout} ran.
          </p>
        </Banner>
      )}
    </div>
  )
}
