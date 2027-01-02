import { useEffect, useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { usePermissions } from '@/features/auth/usePermissions'
import { ApiHttpError } from '@/lib/api'
import { changedSettings, draftFrom, holdFields, numberFields, readHostSettings, testSignOfLife, writeHostSettings,
  type Draft, type HoldKey, type HostSettings, type NumberKey } from './hostSettings'

type Row = { name: string; warning?: NumberKey; critical?: NumberKey; hold?: HoldKey; detail?: string }
const rows: Row[] = [
  { name: 'Free space, large disk', warning: 'free_warning_gib', critical: 'free_critical_gib', hold: 'hold_free_space' },
  { name: 'Free space, small disk', warning: 'free_warning_percent', critical: 'free_critical_percent', detail: 'Uses the same free-space hold.' },
  { name: 'Free files', hold: 'hold_free_files', detail: 'Uses the percentage limits.' },
  { name: 'Read-only disk', hold: 'hold_read_only', detail: 'Critical when writing stops.' },
  { name: 'Growth in 24 hours', warning: 'growth_gib_per_day' },
  { name: 'Full at the present rate', warning: 'growth_warning_hours', critical: 'growth_critical_hours', hold: 'hold_growth' },
  { name: 'Free memory', critical: 'memory_min_mb', hold: 'hold_memory' },
  { name: 'Swap in use', warning: 'swap_warning_percent' },
  { name: 'Response and timed-out calls', detail: 'Recorded only.' },
]
const driveLetters = [...'ABCDEFGHIJKLMNOPQRSTUVWXYZ']
const message = (error: unknown) => error instanceof Error ? error.message : 'Host settings could not be read or saved.'

export function HostSettingsPage() {
  const { role, rolePending } = usePermissions()
  if (rolePending) return <p role="status" className="p-4">Checking access…</p>
  if (role !== 'admin') return <p role="alert" className="p-4">Only an admin can view or change host limits.</p>
  return <HostSettingsForm />
}

function HostSettingsForm() {
  const [snapshot, setSnapshot] = useState<HostSettings | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [folder, setFolder] = useState('')
  const [signAddress, setSignAddress] = useState('')
  const [clearSign, setClearSign] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [invalid, setInvalid] = useState<NumberKey[]>([])
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [stale, setStale] = useState(false)
  const [read, setRead] = useState(0)

  function accept(value: HostSettings) {
    setSnapshot(value)
    setDraft(draftFrom(value, value.added_folders, value.windows_drive))
    setSignAddress('')
    setClearSign(false)
  }
  useEffect(() => {
    const controller = new AbortController()
    void readHostSettings(controller.signal).then(value => {
      if (!controller.signal.aborted) accept(value)
    }).catch(error => { if (!controller.signal.aborted) setError(message(error)) })
    return () => controller.abort()
  }, [read])

  function reload() {
    setSnapshot(null)
    setDraft(null)
    setError(null)
    setStale(false)
    setNotice(null)
    setInvalid([])
    setFolder('')
    setSignAddress('')
    setClearSign(false)
    setRead(value => value + 1)
  }
  if (!snapshot || !draft) return <div className="p-4 space-y-3"><h1 className="text-xl font-semibold">Host limits</h1>
    {error ? <><p role="alert">{error}</p><Button onClick={reload}>Reload settings</Button></> : <p role="status">Loading host settings…</p>}
  </div>

  const policy = snapshot
  const values = draft
  const windows = policy.automatic_folders?.some(item => item.role === 'windows_drive') ?? false
  const visibleRows = windows ? [...rows, { name: 'Windows drive', hold: 'hold_windows' as const }] : rows
  function edit(next: Draft) {
    setDraft(next)
    setInvalid([])
    if (!stale) setError(null)
    setNotice(null)
  }
  function defaults() {
    const next = draftFrom(policy.default_limits, values.folders, values.drive)
    if (!windows) next.holds.hold_windows = values.holds.hold_windows
    edit(next)
  }
  function addFolder() {
    const path = folder.trim()
    if (!path.startsWith('/') || path.split('/').includes('..') || values.folders.includes(path) || values.folders.length >= 10) {
      setError('Enter an absolute, new folder path. Up to 10 folders may be watched.')
      setNotice(null)
      return
    }
    edit({ ...values, folders: [...values.folders, path] })
    setFolder('')
  }
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || stale) return
    const result = changedSettings(policy, values)
    if ('error' in result) {
      setInvalid(result.invalid)
      setError(result.error)
      return
    }
    if (clearSign) result.patch.sign_of_life_url = null
    else if (signAddress) result.patch.sign_of_life_url = signAddress
    if (!Object.keys(result.patch).length) {
      setNotice('No changes to save.')
      setError(null)
      return
    }
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      accept(await writeHostSettings(result.patch, policy.policy_revision))
      setNotice('Settings saved.')
    } catch (error) {
      setStale(error instanceof ApiHttpError && error.status === 409)
      setError('sign_of_life_url' in result.patch && !(error instanceof ApiHttpError && error.status === 409)
        ? 'Host settings could not be saved. Check the HTTPS address and try again.' : message(error))
    } finally { setBusy(false) }
  }
  async function testSign() {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      setNotice((await testSignOfLife()).ok ? 'Test succeeded.' : 'Test failed.')
    } catch {
      setNotice('Test failed.')
    } finally { setBusy(false) }
  }
  function limit(key?: NumberKey) {
    if (!key) return <span className="hidden text-muted-foreground md:block">—</span>
    return <label className="min-w-0 space-y-1 text-xs"><span>{numberFields[key]}</span>
      <Input type="number" step="any" value={values.numbers[key]} className={invalid.includes(key) ? "border-destructive" : undefined} aria-invalid={invalid.includes(key)} aria-describedby={invalid.includes(key) ? "host-settings-error" : undefined}
        onChange={event => edit({ ...values, numbers: { ...values.numbers, [key]: event.target.value } })} />
    </label>
  }
  function hold(key?: HoldKey, shared = false) {
    if (!key) return <span className="text-xs text-muted-foreground md:pt-5"><span className="md:hidden">Holds new work: </span>{shared ? 'Shared' : 'No'}</span>
    return <label className="flex min-w-0 items-center gap-2 text-sm md:pt-5">
      <input type="checkbox" aria-label={`${holdFields[key]}: hold new work at critical`} checked={values.holds[key]}
        onChange={event => edit({ ...values, holds: { ...values.holds, [key]: event.target.checked } })} /> <span><span className="md:hidden">Hold new work </span>At critical</span>
    </label>
  }

  return <form className="min-w-0 space-y-6 p-4 md:p-6" noValidate onSubmit={save}>
    <header><h1 className="text-2xl font-semibold">Host limits</h1><p className="text-sm text-muted-foreground">For the whole factory. Only an admin can change them. Each change is in the audit log.</p></header>
    {snapshot.repair_guidance && <p role="status" className="rounded border p-3 text-sm">{snapshot.repair_guidance}</p>}
    <fieldset disabled={busy} className="min-w-0 space-y-6">
      <section aria-labelledby="host-limits"><h2 id="host-limits" className="mb-2 text-lg font-semibold">Limits</h2>
        <div className="divide-y rounded-lg border bg-card">
          <div className="hidden grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)_minmax(0,1fr)_minmax(0,0.8fr)] gap-3 p-3 text-xs font-medium text-muted-foreground md:grid"><span>Signal</span><span>Warning</span><span>Critical</span><span>Holds new work</span></div>
          {visibleRows.map(row => <div key={row.name} className="grid min-w-0 grid-cols-1 gap-3 p-3 md:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)_minmax(0,1fr)_minmax(0,0.8fr)]">
            <div className="min-w-0"><h3 className="text-sm font-semibold">{row.name}</h3>{row.detail && <p className="text-xs text-muted-foreground">{row.detail}</p>}</div>
            {limit(row.warning)}{limit(row.critical)}{hold(row.hold, row.name === "Free space, small disk")}
          </div>)}
        </div>
        <p className="mt-2 text-sm text-muted-foreground">The lower of the two free-space limits counts. Growth must be critical for ten minutes before it holds new work. Low memory holds new work at once, and levels recover after five better minutes.</p>
      </section>
      <section aria-labelledby="host-folders" className="space-y-2"><h2 id="host-folders" className="text-lg font-semibold">Watched folders</h2>
        <div className="min-w-0 space-y-3 rounded-lg border bg-card p-3 text-sm">
          <p>The factory watches its data, database, workspaces, agent home and system temporary folders. Folders on the same disk give one row.</p>
          {snapshot.automatic_folders === null && <p className="text-muted-foreground">The current automatic folder list is unavailable.</p>}
          {snapshot.automatic_folders && <ul aria-label="Automatically watched folders" className="space-y-1">{snapshot.automatic_folders.map((item, index) => <li key={`${item.role}:${index}`} className="break-all font-mono text-xs">{item.path ?? `${item.role}: unknown`}</li>)}</ul>}
          {draft.folders.length > 0 && <ul aria-label="Extra watched folders" className="space-y-2">{draft.folders.map(path => <li key={path} className="flex flex-wrap items-center justify-between gap-2"><code className="min-w-0 break-all text-xs">{path}</code><Button type="button" variant="outline" size="sm" aria-label={`Remove ${path}`} onClick={() => edit({ ...draft, folders: draft.folders.filter(item => item !== path) })}>Remove</Button></li>)}</ul>}
          {windows && <div className="space-y-1">
            <label htmlFor="windows-drive" className="block">Drive that holds the Linux disk</label>
            <select id="windows-drive" className="h-10 rounded-md border border-input bg-background px-3 text-sm" value={draft.drive} onChange={event => edit({ ...draft, drive: event.target.value })}>
              <option value="">Ask Windows</option>
              {driveLetters.map(letter => <option key={letter} value={letter}>{letter}:</option>)}
            </select>
            <p className="text-muted-foreground">Choose a letter if the Windows drive cannot be read. The drive must be mounted in Linux. A change counts from the next disk reading.</p>
          </div>}
          <label className="block space-y-1">Also watch this folder<Input value={folder} placeholder="/data/builds" onChange={event => setFolder(event.target.value)} /></label>
          <p className="text-muted-foreground">Up to 10 folders. The Host page shows the free space of their disk.</p>
          <Button type="button" variant="outline" disabled={!folder.trim() || draft.folders.length >= 10} onClick={addFolder}>Add folder</Button>
        </div>
      </section>
      <section className="space-y-3 rounded-lg border p-4">
        <h2 className="font-semibold">Sign of life</h2>
        <p className="text-sm text-muted-foreground">Calls your monitoring service every five minutes while the controller's loops turn.</p>
        <p className="text-sm">{clearSign ? 'The saved address will be cleared when you save.' : policy.sign_of_life_configured ? 'Address configured.' : 'No address configured.'}</p>
        <label className="block space-y-1">Secret HTTPS address
          <Input type="password" autoComplete="new-password" value={signAddress} onChange={event => {
            setSignAddress(event.target.value)
            setClearSign(false)
            setNotice(null)
          }} />
        </label>
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" disabled={!policy.sign_of_life_configured || !!signAddress || clearSign || stale} onClick={testSign}>Test saved address</Button>
          <Button type="button" variant="outline" disabled={!policy.sign_of_life_configured || clearSign || stale} onClick={() => {
            setClearSign(true)
            setSignAddress('')
            setNotice(null)
          }}>Clear saved address</Button>
        </div>
      </section>
      {error && <p id="host-settings-error" role="alert" className="rounded border border-destructive p-3 text-sm text-destructive">{error}</p>}
      {notice && <p role="status" className="text-sm">{notice}</p>}
      <div className="flex flex-wrap gap-2"><Button type="submit" disabled={stale}>Save</Button><Button type="button" variant="outline" onClick={defaults}>Use the default limits</Button>{stale && <Button type="button" variant="outline" onClick={reload}>Reload settings</Button>}</div>
    </fieldset>
  </form>
}
