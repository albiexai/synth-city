import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { ApiHttpError } from '@/lib/api'
import { cn } from '@/lib/utils'
import { useObservation } from '@/features/factory/reads'
import { useDirectorCredential, usePermissions } from '@/features/auth/usePermissions'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'
import { useOperatorTokenFlow } from '@/features/agent-teams/useOperatorTokenFlow'
import { useAuthState } from '@/features/auth/useSession'
import { ChecksByArea, type FixActions } from './components/ChecksByArea'
import { ConnectPhone } from './components/ConnectPhone'
import { FixPreviewDialog } from './components/FixPreviewDialog'
import { SettingsInForce } from './components/SettingsInForce'
import { StateBanners } from './components/StateBanners'
import { ageText, DOCTOR_COMMAND, minutesSince, refreshChecks } from './api'
import type { CheckFix, InstallationChecks, InstallationSettings } from './types'

const KEYLESS = 'Set an operator key in backend/.env to enable one-click fixes. Printed commands still work.'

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

function ReadFailure({ error, note, onEnterKey }: { error: Error | null; note?: string; onEnterKey?: () => void }) {
  return (
    <div role="alert" className="flex flex-wrap items-center gap-3 rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm">
      <p className="min-w-0 break-words">{error?.message}{error && note ? ' ' : ''}{note}</p>
      {onEnterKey && <Button type="button" size="sm" variant="outline" onClick={onEnterKey}>Enter the Director key</Button>}
    </div>
  )
}

/** #2285: the refusals that a Director key answers. A refused session or a 403 is not one of them. */
function keyRefusal(error: Error | null): 'operator_token_required' | 'operator_token_invalid' | null {
  if (!(error instanceof ApiHttpError) || error.status !== 401) return null
  return error.detailCode === 'operator_token_required' || error.detailCode === 'operator_token_invalid' ? error.detailCode : null
}

// A refused read (the Director key is missing or was rejected) removes the guarded data from the page.
const refused = (error: Error | null) => error instanceof ApiHttpError && (error.status === 401 || error.status === 403)

/** The browser clock, so a result that grows old on screen is noticed without a new read. */
function useNow(periodMs = 30_000) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), periodMs)
    return () => window.clearInterval(timer)
  }, [periodMs])
  return now
}

/** Unknown is never pass: when freshness cannot be shown, a passing result is shown as unknown. */
function withoutPasses(data: InstallationChecks): InstallationChecks {
  const results = data.results.map(row => row.state === 'pass' ? { ...row, state: 'unknown' as const, summary: `${row.summary} (last result out of date)` } : row)
  return { ...data, results, counts: { ...data.counts, unknown: data.counts.unknown + data.counts.pass, pass: 0 } }
}

export function InstallationPage() {
  const [params, setParams] = useSearchParams()
  const tab = params.get('tab') === 'settings' ? 'settings' : 'checks'
  const permissions = usePermissions()
  const credential = useDirectorCredential()
  // H8: with sign-in on, the page is for admins. A known member sees one line and the page reads nothing. Only a
  // stored session can be a member, so with one the page waits until who it is is known before it reads.
  const member = permissions.mode === 'session' && permissions.role === 'member'
  const access = useTeamAction('settings')
  const { session, known, credential: heldCredential, statusFailed, identityReadFinished } = useAuthState()
  // #2285: `known` falls to false at every auth refresh round (a focus, a 403, a users write). Reading on that flag blanked
  // the page and closed the open fix. Who it is stays settled for the credential it was read for; another credential waits.
  // A read that ended in an error settles it too, and a failed status read does not hold the page: unknown is not denied,
  // so the server answers the checks read (#2221).
  const [knownFor, setKnownFor] = useState<string | null | undefined>(undefined)
  if ((known || identityReadFinished) && knownFor !== heldCredential) setKnownFor(heldCredential)
  const reading = !member && !(session && !statusFailed && knownFor !== heldCredential)
  const checks = useObservation<InstallationChecks>(reading ? 'installation/checks' : null)
  const settings = useObservation<InstallationSettings>(reading && tab === 'settings' ? 'installation/settings' : null)
  const [busy, setBusy] = useState(false)
  const [fixing, setFixing] = useState<CheckFix | null>(null)
  const now = useNow()
  const keyFlow = useOperatorTokenFlow('to read the installation checks')

  /** #2285: with sign-in off and a key configured, a tab with no (or a rejected) key enters one here, then reads again. */
  async function enterKey(refusal: 'operator_token_invalid' | 'operator_token_required') {
    const rejected = refusal === 'operator_token_invalid'
    if (rejected) keyFlow.clearStoredToken()
    const credential = await keyFlow.requestToken(rejected ? 'The Director key was rejected. Enter a valid key.' : null)
    if (credential) await Promise.all([checks.refresh(), settings.refresh()])
  }

  async function checkNow() {
    if (!access.isAllowed()) return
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

  const age = checks.data?.checked_at ? now - Date.parse(checks.data.checked_at) : null
  const expired = age !== null && !Number.isNaN(age) && checks.data !== null && age > 2 * checks.data.interval_seconds * 1000
  const unverified = checks.error !== null || expired
  const data = checks.data && !refused(checks.error) ? (unverified ? withoutPasses(checks.data) : checks.data) : null
  const where = data?.layout.source === 'file' ? `layout file ${data.layout.path}` : 'derived layout'
  // Keyless Quick start: with sign-in off a configured key guards every checks read, so a read that succeeded with no
  // stored key means no key is configured, and a one-click fix would be refused. An admin session needs no key.
  const keyless = data !== null && !checks.error && permissions.mode === 'signin_off' && credential === null
  const actions: FixActions = { open: (fix) => access.run(() => setFixing(fix)), blocked: keyless ? KEYLESS : access.reason }

  if (member) {
    return (
      <section className="space-y-4">
        <h2 className="text-2xl font-semibold">Installation</h2>
        <p role="status" className="text-muted-foreground">Only admins can view the installation.</p>
      </section>
    )
  }
  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <h2 className="text-2xl font-semibold">Installation</h2>
          {tab === 'checks' && data && (
            <p className="break-words text-muted-foreground">
              {data.mode ? `${MODES[data.mode]} mode · ` : ''}<span className="hidden md:inline">{where} · </span>checked {ageText(minutesSince(data.checked_at))}
            </p>
          )}
        </div>
        {tab === 'checks' && (
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" onClick={copyDoctor}>Copy doctor command</Button>
            {/* On a phone, Check now sits below the first two counts instead, but only while the counts are shown. */}
            <Button className={data ? 'max-md:hidden' : undefined} onClick={checkNow} disabled={busy}>{busy ? 'Checking…' : 'Check now'}</Button>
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
          refused(checks.error) || (checks.error && !checks.data) ? <ReadFailure error={checks.error} onEnterKey={keyRefusal(checks.error) ? () => void enterKey(keyRefusal(checks.error)!) : undefined} />
            : !data ? <p className="text-muted-foreground">Loading the installation checks…</p>
              : (
                <>
                  {unverified && (
                    <ReadFailure
                      error={checks.error}
                      note={checks.error
                        ? 'Results shown may be out of date, so none of them counts as passing.'
                        : 'These results are older than two check intervals, so none of them counts as passing.'}
                    />
                  )}
                  <StateBanners checks={data} onCheck={checkNow} busy={busy} />
                  {keyless && (
                    <div role="note" aria-label="Fixes need a key" className="rounded-md border bg-muted/50 p-3 text-sm">
                      <p className="font-semibold">Keyless Quick start: fixes need a key</p>
                      <p className="text-muted-foreground">{KEYLESS}</p>
                    </div>
                  )}
                  <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                    <Count label="Required failing" value={data.counts.required_failing} tone={data.counts.required_failing > 0 ? 'text-destructive' : undefined} />
                    <Count label="Unknown" value={data.counts.unknown} />
                    <Button className="col-span-2 min-h-11 w-full md:hidden" onClick={checkNow} disabled={busy}>{busy ? 'Checking…' : 'Check now'}</Button>
                    <Count label="Warnings" value={data.counts.warn} />
                    <Count label="Passing" value={data.counts.pass} tone={data.counts.pass > 0 ? 'text-success' : undefined} />
                  </div>
                  <ChecksByArea results={data.results} onCheck={checkNow} busy={busy} actions={actions} />
                  {access.allowed && fixing?.action_id && (
                    <FixPreviewDialog actionId={fixing.action_id} label={fixing.text} onClose={() => setFixing(null)} onDone={checks.refresh} />
                  )}
                </>
              )
        )}
        {tab === 'settings' && (
          refused(settings.error) || (settings.error && !settings.data) ? <ReadFailure error={settings.error} onEnterKey={keyRefusal(settings.error) ? () => void enterKey(keyRefusal(settings.error)!) : undefined} />
            : !settings.data ? <p className="text-muted-foreground">Loading the settings…</p>
              : (
                <>
                  {settings.error && <ReadFailure error={settings.error} note="The values shown may be out of date." />}
                  <ConnectPhone />
                  <SettingsInForce settings={settings.data} />
                </>
              )
        )}
      </div>
      {keyFlow.tokenDialog}
    </section>
  )
}
