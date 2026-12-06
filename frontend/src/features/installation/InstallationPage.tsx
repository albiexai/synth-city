import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { useObservation } from '@/features/factory/reads'
import { ChecksByArea } from './components/ChecksByArea'
import { SettingsInForce } from './components/SettingsInForce'
import { StateBanners } from './components/StateBanners'
import { ageText, DOCTOR_COMMAND, minutesSince, refreshChecks } from './api'
import type { InstallationChecks, InstallationSettings } from './types'

const TABS = [['checks', 'Checks'], ['settings', 'Settings in force']] as const
const MODES = { quick_start: 'Quick start', dedicated: 'Dedicated' } as const

function Count({ label, value, tone }: { label: string; value: number; tone?: string }) {
  return (
    <div className="rounded-lg border bg-card p-4">
      <p className="text-sm text-muted-foreground">{label}</p>
      <p className={cn('text-2xl font-bold', tone)}>{value}</p>
    </div>
  )
}

function ReadFailure({ error }: { error: Error }) {
  return <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm">{error.message}</p>
}

export function InstallationPage() {
  const [params, setParams] = useSearchParams()
  const tab = params.get('tab') === 'settings' ? 'settings' : 'checks'
  const checks = useObservation<InstallationChecks>('installation/checks')
  const settings = useObservation<InstallationSettings>(tab === 'settings' ? 'installation/settings' : null)
  const [busy, setBusy] = useState(false)

  async function checkNow() {
    setBusy(true)
    try {
      await refreshChecks()
      await checks.refresh()
    } catch (error) {
      toast.error(error instanceof Error ? error.message : 'The checks could not run.')
    } finally {
      setBusy(false)
    }
  }
  const copyDoctor = () => navigator.clipboard.writeText(DOCTOR_COMMAND).then(
    () => toast.success('Copied the doctor command.'), () => toast.error(`Copy failed. Run: ${DOCTOR_COMMAND}`),
  )

  const data = checks.data
  const where = data?.layout.source === 'file' ? `layout file ${data.layout.path}` : 'derived layout'
  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h2 className="text-2xl font-semibold">Installation</h2>
          {tab === 'checks' && data && (
            <p className="break-words text-muted-foreground">
              {data.mode ? `${MODES[data.mode]} mode · ` : ''}{where} · checked {ageText(minutesSince(data.checked_at))}
            </p>
          )}
        </div>
        {tab === 'checks' && (
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" onClick={copyDoctor}>Copy doctor command</Button>
            <Button onClick={checkNow} disabled={busy}>{busy ? 'Checking…' : 'Check now'}</Button>
          </div>
        )}
      </div>
      <div role="tablist" aria-label="Installation sections" className="flex flex-wrap gap-1 border-b">
        {TABS.map(([key, name]) => (
          <button
            key={key} role="tab" aria-selected={tab === key} id={`installation-tab-${key}`} aria-controls="installation-panel"
            onClick={() => setParams(key === 'checks' ? {} : { tab: key }, { replace: true })}
            className={cn(
              '-mb-px min-h-11 border-b-2 px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring',
              tab === key ? 'border-primary text-foreground' : 'border-transparent text-muted-foreground hover:text-foreground',
            )}
          >{name}</button>
        ))}
      </div>
      <div role="tabpanel" id="installation-panel" aria-labelledby={`installation-tab-${tab}`} className="space-y-4">
        {tab === 'checks' && (
          checks.error && !data ? <ReadFailure error={checks.error} />
            : !data ? <p className="text-muted-foreground">Loading the installation checks…</p>
              : (
                <>
                  <StateBanners checks={data} onCheck={checkNow} busy={busy} />
                  <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                    <Count label="Required failing" value={data.counts.required_failing} tone={data.counts.required_failing > 0 ? 'text-destructive' : undefined} />
                    <Count label="Unknown" value={data.counts.unknown} />
                    <Count label="Warnings" value={data.counts.warn} />
                    <Count label="Passing" value={data.counts.pass} tone="text-success" />
                  </div>
                  <ChecksByArea results={data.results} onCheck={checkNow} busy={busy} />
                </>
              )
        )}
        {tab === 'settings' && (
          settings.error && !settings.data ? <ReadFailure error={settings.error} />
            : !settings.data ? <p className="text-muted-foreground">Loading the settings…</p>
              : <SettingsInForce settings={settings.data} />
        )}
      </div>
    </section>
  )
}
