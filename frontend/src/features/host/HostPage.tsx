import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter,
  AlertDialogHeader, AlertDialogTitle, AlertDialogTrigger } from '@/components/ui/alert-dialog'
import { Button, buttonVariants } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { fetchAgentTeamPresets } from '@/features/agent-teams/api'
import { usePermissions } from '@/features/auth/usePermissions'
import { DiskHistory, Spark, type Limits } from './FreeSpaceChart'
import { amount, clockTime, endException, GIB, hostView, readHostReport, STALE_MS, startException, type Disk, type HostReport, type HostState, type Problem } from './hostReport'
import { HostSections } from './HostSections'
import { tones, waitingTeams, withOutage } from './hostSections'
import { readHostSettings, type HostSettings } from './hostSettings'

const REFRESH_MS = 60_000
export function HostPage() {
  const { role, rolePending } = usePermissions()
  if (rolePending) return <p role="status" className="p-4">Checking access…</p>
  if (role !== 'admin') return <p role="alert" className="p-4">Only an admin can view the host.</p>
  return <HostReportView />
}

/** The lower of the two configured values counts, as in the levels of the server. */
function limitsOf(settings: HostSettings | null, disk: Disk): Limits {
  if (!settings || !disk.space) return null
  const total = disk.space.total_bytes
  const of = (gib: number, percent: number) => Math.min(gib * GIB, total * percent / 100)
  return { warning: of(settings.free_warning_gib, settings.free_warning_percent), critical: of(settings.free_critical_gib, settings.free_critical_percent) }
}

function HostReportView() {
  const [read, setRead] = useState<{ report: HostReport | null; serverAt: number | null; readAt: number; mono: number; failed: boolean }>(
    { report: null, serverAt: null, readAt: 0, mono: 0, failed: false })
  const [settings, setSettings] = useState<HostSettings | null>(null)
  const [request, setRequest] = useState(0)
  const [clock, setClock] = useState(() => ({ wall: Date.now(), mono: performance.now() }))
  const [open, setOpen] = useState<string | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    // The age counts from here: the answer can be on its way for any time after its Date.
    const sent = { wall: Date.now(), mono: performance.now() }
    void readHostReport(controller.signal).then(({ report, serverAt }) => {
      if (controller.signal.aborted) return
      setClock({ wall: Date.now(), mono: performance.now() })
      setRead({ report, serverAt, readAt: sent.wall, mono: sent.mono, failed: false })
    }).catch(() => { if (!controller.signal.aborted) setRead(value => ({ ...value, failed: true })) })
    // The limit lines are extra: without the settings the page draws none.
    void readHostSettings(controller.signal).then(value => { if (!controller.signal.aborted) setSettings(value) }).catch(() => {})
    return () => controller.abort()
  }, [request])
  useEffect(() => {
    const timer = window.setInterval(() => setClock({ wall: Date.now(), mono: performance.now() }), 10_000)
    return () => window.clearInterval(timer)
  }, [])
  // Only a bounded report is read again by itself: an unbounded one is large enough to stall the controller.
  const bounded = Boolean(read.report?.step_seconds)
  useEffect(() => {
    if (!bounded) return
    const timer = window.setInterval(() => setRequest(value => value + 1), REFRESH_MS)
    return () => window.clearInterval(timer)
  }, [bounded])

  const reload = () => setRequest(value => value + 1)
  // The monotonic clock holds when the browser clock is set back; the browser clock counts a sleep of the computer.
  const elapsed = Math.max(0, clock.mono - read.mono, clock.wall - read.readAt)
  const view = read.report && hostView(read.report, { serverAt: read.serverAt, readAt: read.readAt, elapsed, failed: read.failed })
  const now = read.serverAt === null ? clock.wall : read.serverAt + elapsed
  const step = (read.report?.step_seconds ?? 60) * 1000
  const seconds = Math.round(elapsed / 1000)
  const old = read.failed || elapsed > STALE_MS
  // The names are read only when a team waits after a restart. Without them the number of the team stands.
  const [names, setNames] = useState(new Map<number, string>())
  const waiting = Boolean(read.report && waitingTeams(read.report))
  useEffect(() => {
    if (!waiting) return
    let gone = false
    void fetchAgentTeamPresets().then(({ presets }) => { if (!gone) setNames(new Map(presets.map(preset => [preset.id, preset.name]))) }).catch(() => {})
    return () => { gone = true }
  }, [waiting])
  return <div className="space-y-5">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h1 className="text-2xl font-semibold">Host</h1>
        {view && <p className="text-sm text-muted-foreground">Read {seconds < 60 ? `${seconds} seconds` : `${Math.round(seconds / 60)} minutes`} ago · values of the last 48 hours</p>}
      </div>
      <div className="flex gap-2">
        <Button variant="outline" className="min-h-11 md:min-h-9" onClick={reload}>Reload</Button>
        <Link to="/host/settings" className={buttonVariants({ variant: 'outline', className: 'min-h-11 md:min-h-9' })}>Host limits</Link>
      </div>
    </div>
    {!view && (read.failed ? <p role="alert">The host report could not be read. The state of the host is not known.</p>
      : <p role="status">Reading the host…</p>)}
    {view && <>
      <State {...old || !read.report ? view.state : withOutage(view.state, read.report, names)} />
      <Problems problems={view.problems} report={read.report} reload={reload} />
      <section className="space-y-2" aria-labelledby="host-disks">
        <div className="flex flex-wrap items-baseline gap-x-3"><h2 id="host-disks" className="font-semibold">Disk space</h2>
          {settings && <span className="text-xs text-muted-foreground">Dashed line: warning limit. Dotted line: critical limit</span>}
          {bounded && <span className="text-xs text-muted-foreground">Lines show the worst value of each half hour.</span>}</div>
        <Card className="divide-y">
          {view.disks.length === 0 && <p className="p-4 text-sm text-muted-foreground">No disk has been read yet.</p>}
          {view.disks.map(disk => <DiskRow key={disk.key} disk={disk} limits={limitsOf(settings, disk)} now={now} step={step} binned={bounded}
            open={open === disk.key} toggle={() => setOpen(value => value === disk.key ? null : disk.key)} />)}
        </Card>
      </section>
      {read.report && <HostSections report={read.report} at={{ old, now: read.serverAt === null ? null : now }} clock={now} step={step} />}
    </>}
  </div>
}

function State({ tone, title, lines, teams }: HostState) {
  const { Icon, icon, card } = tones[tone]
  return <Card data-testid="host-state" role={tone === 'critical' ? 'alert' : 'status'} className={`flex gap-3 p-4 ${card}`}>
    <Icon aria-hidden="true" className={`mt-0.5 h-6 w-6 shrink-0 ${icon}`} />
    <div className="min-w-0 space-y-1 break-words"><p className="text-lg font-semibold leading-tight">{title}</p>
      {lines.map(line => <p key={line} className="text-sm">{line}</p>)}
      {teams?.map(team => <p key={team.id} className="text-sm"><Link to={`/teams/${team.id}`} className="underline">Open the team {team.name} to start it</Link></p>)}</div>
  </Card>
}

/** "Start new work anyway", one for each problem (#3705). The server decides again: this read can be a minute old. */
function Problems({ problems, report, reload }: { problems: Problem[]; report: HostReport | null; reload: () => void }) {
  const [error, setError] = useState<string | null>(null)
  // The report that an action was based on: until the next one arrives, the page does not know the result.
  const [used, setUsed] = useState<HostReport | null>(null)
  const act = async (action: () => Promise<unknown>) => {
    setUsed(report); setError(null)
    await action().catch((reason: unknown) => setError(reason instanceof Error ? reason.message : 'The answer is not known.'))
    reload()
  }
  const button = { variant: 'outline', className: 'min-h-11 md:min-h-9', disabled: used === report } as const
  return <>
    {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
    {problems.length > 0 && <Card role="group" aria-label="Problems that hold new work" className="divide-y">
      {problems.map(({ source, reason, sentence, exception }) => <div key={`${source} ${reason}`} className="flex flex-wrap items-center justify-between gap-3 p-4">
        <div className="min-w-0 break-words text-sm"><p className="font-semibold">{sentence}</p>
          <p className="text-muted-foreground">{exception ? `New work starts anyway until ${clockTime(exception.until)}, or until this problem ends.` : 'New work waits.'}</p></div>
        {exception ? <Button {...button} aria-label={`End now: ${sentence}`} onClick={() => void act(() => endException(exception.id))}>End now</Button>
          : <AlertDialog>
            <AlertDialogTrigger asChild><Button {...button} aria-label={`Start new work anyway: ${sentence}`}>Start new work anyway</Button></AlertDialogTrigger>
            <AlertDialogContent>
              <AlertDialogHeader><AlertDialogTitle>Start new work anyway?</AlertDialogTitle>
                <AlertDialogDescription className="break-words">{sentence}. New work starts despite this problem until it ends, for 4 hours at most. You can end this earlier. Other problems still hold new work. The audit log keeps your name.</AlertDialogDescription></AlertDialogHeader>
              <AlertDialogFooter><AlertDialogCancel>Cancel</AlertDialogCancel>
                <AlertDialogAction onClick={() => void act(() => startException(source, reason))}>Start new work</AlertDialogAction></AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>}
      </div>)}
    </Card>}
  </>
}

function DiskRow({ disk, limits, now, step, binned, open, toggle }: {
  disk: Disk; limits: Limits; now: number; step: number; binned: boolean; open: boolean; toggle: () => void
}) {
  const { Icon, icon } = tones[disk.chip.tone]
  return <div role="group" aria-label={disk.name} className="space-y-3 p-4">
    <div className="grid grid-cols-[1fr_auto] items-center gap-x-4 gap-y-1 xl:grid-cols-[minmax(140px,18rem)_minmax(180px,16rem)_minmax(180px,1fr)_130px_80px]">
      <div className="min-w-0"><div className="break-all font-semibold">{disk.name}</div><div className="break-all text-xs text-muted-foreground">{disk.folders}</div></div>
      <div className="col-span-2 xl:col-span-1">
        <div className="text-lg font-semibold tabular-nums">{disk.space
          ? <>{amount(disk.space.free_bytes / GIB)} GiB <span className="text-sm font-normal text-muted-foreground">free of {amount(disk.space.total_bytes / GIB)} GiB</span></>
          : 'Cannot be read'}</div>
        <div className="text-xs text-muted-foreground">{disk.space?.read_only ? 'Nothing can be written.' : disk.space ? disk.trend : disk.lastKnown}</div>
      </div>
      <div className="col-span-2 xl:col-span-1"><Spark disk={disk} limits={limits} now={now} step={step} /></div>
      <div data-testid="host-chip" className="col-start-2 row-start-1 flex items-center gap-1 whitespace-nowrap text-sm font-semibold xl:col-start-auto xl:row-start-auto">
        <Icon aria-hidden="true" className={`h-4 w-4 ${icon}`} />{disk.chip.text}
      </div>
      <Button variant="link" className="h-auto min-h-11 justify-start p-0 md:min-h-9" aria-label={`Details: ${disk.name}`} aria-expanded={open} onClick={toggle}>Details</Button>
    </div>
    {open && <DiskHistory disk={disk} limits={limits} now={now} step={step} binned={binned} />}
  </div>
}
