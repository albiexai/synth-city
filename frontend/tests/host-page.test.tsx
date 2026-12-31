import { act, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HostPage } from '@/features/host/HostPage'
import { flattenNav } from '@/components/layout/navTable'
import { fixtureFetch, jsonResponse, renderRoute } from './helpers/factory'

const auth = vi.hoisted(() => ({ role: 'admin' as 'admin' | 'member' | null, rolePending: false }))
vi.mock('@/features/auth/usePermissions', () => ({ usePermissions: () => auth }))

const GIB = 1024 ** 3
const NOW = new Date('2027-03-02T12:00:00Z').getTime()
/** A server time, which carries no zone, some hours before now. */
const ago = (hours: number) => new Date(NOW - hours * 3600_000).toISOString().slice(0, -1)

type Disk = { key: string | null; main?: boolean; folders?: string[][]; free?: number; total?: number; readOnly?: boolean; unknown?: boolean }
const root: Disk = { key: '8:1', main: true, folders: [['data', '/factory/data']], free: 612, total: 1007 }
const tmp: Disk = { key: '8:2', folders: [['system', '/var/tmp']], free: 31, total: 39 }
const windows: Disk = { key: 'windows:C', folders: [['windows_drive', 'C:']], free: 3.8, total: 951 }
const space = (disk: Disk, free = disk.free!) => disk.unknown ? null : {
  free_bytes: free * GIB, total_bytes: disk.total! * GIB, free_files: 5_000_000, total_files: 6_000_000,
  read_only: disk.readOnly ?? false,
}
const current = (disk: Disk) => ({ source_key: disk.key, main: disk.main ?? false, folders: disk.folders,
  values: space(disk), error: disk.unknown ? 'cannot be read' : null })
const stored = (disk: Disk, hours: number, free?: number) => ({
  source_key: disk.key ?? `folder:${disk.folders![0][1]}`, kind: 'disk', observed_at: ago(hours),
  values: disk.unknown ? null : { ...space(disk, free)!, main: disk.main ?? false, folders: disk.folders },
})
const level = (disk: Disk, reason: string, severity: string) =>
  ({ source_key: disk.key, reason, level: severity, started_at: ago(0.5) })
const report = (disks: Disk[], extra: Record<string, unknown> = {}) => ({
  readings: disks.map(disk => stored(disk, 0)), current_readings: disks.map(current), current_levels: [],
  current_holds: { restoring: false, held: [] }, levels: [], holds: [], exceptions: [], gaps: [], gap_teams: [],
  ...extra,
})
const memory = { source_key: 'memory', kind: 'memory', observed_at: ago(0), values: { free_bytes: 9 * GIB, total_bytes: 15 * GIB } }
const limits = { free_warning_gib: 20, free_critical_gib: 5, free_warning_percent: 10, free_critical_percent: 3 }

/** A memory point of a bounded report (#3687): the worst sample of its half hour, with the latest one beside it. */
const binned = (minutes: number, latestMinutes: number, values: typeof memory.values | null = memory.values) =>
  ({ ...memory, observed_at: ago(minutes / 60), latest: { observed_at: ago(latestMinutes / 60), values } })
const withMemory = (point: unknown, extra: Record<string, unknown> = {}) =>
  report([root], { step_seconds: 1800, readings: [stored(root, 0), point], ...extra })

/** How far the browser clock is from the server clock, and the Date of an answer: the server's, none, or a text. */
let skew = 0, dated: boolean | string = true
/** How long an answer takes. Its Date is that of the start: the least age that its values can have. */
let delay = 0
const serve = (body: () => unknown) => fixtureFetch(path => {
  if (path === 'health/host/settings') return jsonResponse(limits)
  if (path === 'agent-teams/presets') return jsonResponse({ presets: [{ id: 7, name: 'Product' }] })
  expect(path).toBe('health/host')
  const value = body()
  if (value instanceof Response) return value
  const headers: Record<string, string> = dated === false ? {} : { Date: dated === true ? new Date(Date.now() - skew).toUTCString() : dated }
  const answer = new Response(JSON.stringify(value), { headers })
  return delay ? new Promise<Response>(resolve => setTimeout(() => resolve(answer), delay)) : answer
})
const open = () => renderRoute(<HostPage />, '/host', '/host')
const band = () => screen.getByTestId('host-state')
const disk = (name: string) => screen.getByRole('group', { name })
const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

beforeEach(() => {
  auth.role = 'admin'; auth.rolePending = false; skew = 0; dated = true; delay = 0
  vi.useFakeTimers({ now: NOW, toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date', 'performance'] })
})
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })

describe('Host page', () => {
  const full = { ...tmp, free: 0.9 }
  const unreadable = { ...tmp, key: null, unknown: true }
  it.each([
    ['healthy disks without a memory reading', report([root]),
      ['The disks are healthy', 'No disk holds new work.', 'no memory reading'], { 'Main disk': 'OK' }],
    ['healthy host with a memory reading', report([root], { readings: [stored(root, 0), memory] }),
      ['The host is healthy', 'Nothing holds new work.'], { 'Main disk': 'OK' }],
    ['memory that cannot be read now', report([root], { readings: [stored(root, 0), { ...memory, observed_at: ago(1 / 60) }, { ...memory, values: null }] }),
      ['The memory cannot be read'], { 'Main disk': 'OK' }],
    ['memory that was last read long ago', report([root], { readings: [stored(root, 0), { ...memory, observed_at: ago(5 / 60) }] }),
      ['The memory cannot be read'], { 'Main disk': 'OK' }],
    ['bounded: an unreadable latest memory sample over a readable worst one', withMemory(binned(1, 0, null)),
      ['The memory cannot be read'], {}],
    ['bounded: an old latest memory sample', withMemory(binned(0, 5)), ['The memory cannot be read'], {}],
    ['bounded: a readable latest memory sample and an older worst one', withMemory(binned(20, 0)), ['The host is healthy'], {}],
    ['bounded: a memory hold while the latest sample is unreadable',
      withMemory(binned(1, 0, null), { current_holds: { restoring: false, held: [['memory', 'memory']] } }),
      ['New work is on hold: memory is low'], {}],
    // The points of a bounded report have no folders: the latest sample has them, and it is the newer one.
    ['bounded: old readings', report([], { current_readings: null, step_seconds: 1800, readings: [{ ...stored(tmp, 20 / 60),
      values: space(tmp), latest: { observed_at: ago(7 / 60), values: stored(tmp, 0).values } }] }),
      ['The last reading is 7 minutes old.'], { 'Temporary files': 'Out of date' }],
    // The two stored rows agree with each other: only the clock shows that they are old.
    ['old stored memory beside live disk readings', report([root], { readings: [stored(root, 7 / 60), { ...memory, observed_at: ago(7 / 60) }] }),
      ['The memory cannot be read'], {}],
    ['a warning while a disk is left out', report([root], { current_levels: [level(root, 'growth', 'warning')], left_out: { current_readings: 1 } }),
      ['The main disk fills unusually fast', 'left some disks, folders or levels out'], { 'Main disk': 'Warning' }],
    ['a hold while a disk is left out', report([full], { current_holds: { restoring: false, held: [['8:2', 'free_space']] },
      current_levels: [level(full, 'free_space', 'critical')], left_out: { current_readings: 1 } }),
      ['New work is on hold', 'left some disks, folders or levels out'], {}],
    ['a slow browser clock: old memory', report([root], { readings: [stored(root, 7 / 60), { ...memory, observed_at: ago(7 / 60) }] }),
      ['The memory cannot be read'], {}, { skew: -420_000 }],
    ['a slow browser clock: current data', report([root], { readings: [stored(root, 0), memory] }),
      ['The host is healthy'], { 'Main disk': 'OK' }, { skew: -3600_000 }],
    ['a fast browser clock: current data', report([root], { readings: [stored(root, 0), memory] }),
      ['The host is healthy'], { 'Main disk': 'OK' }, { skew: 3600_000 }],
    ['an answer without a server time', report([root], { readings: [stored(root, 0), memory] }),
      ['The state of the host is not known', 'The age of the report cannot be checked.'], {}, { dated: false }],
    ['an answer with a server time that is no time', report([root], { readings: [stored(root, 0), memory] }),
      ['The age of the report cannot be checked.'], {}, { dated: 'soon' }],
    ['an answer without a server time, with a hold', report([full], { current_holds: { restoring: false, held: [['8:2', 'free_space']] },
      current_levels: [level(full, 'free_space', 'critical')] }), ['New work is on hold'], {}, { dated: false }],
    ['a slow answer: the time that it took counts', report([root], { readings: [stored(root, 130 / 3600), { ...memory, observed_at: ago(130 / 3600) }] }),
      ['The memory cannot be read'], {}, { delay: 30_000 }],
    ['a slow bounded report: the latest memory sample ages on the way', withMemory(binned(20, 130 / 60)),
      ['The memory cannot be read'], {}, { delay: 30_000 }],
    ['one hold', report([root, full], { current_holds: { restoring: false, held: [['8:2', 'free_space']] },
      current_levels: [level(full, 'free_space', 'critical')] }),
    ['New work is on hold: the disk for temporary files is almost full', '0.9 GiB free of 39 GiB', '/var/tmp',
      'Work that is already running continues.'], { 'Temporary files': 'Critical', 'Main disk': 'OK' }],
    ['two holds, one of them the Windows drive', report([root, { ...tmp, readOnly: true }, windows], {
      current_holds: { restoring: false, held: [['windows:C', 'free_space'], ['8:2', 'read_only']] },
      current_levels: [level(windows, 'free_space', 'critical'), level(tmp, 'read_only', 'critical')] }),
    ['New work is on hold for 2 reasons', 'The Windows drive is almost full', 'The disk for temporary files is read-only'],
    { 'Windows drive': 'Critical', 'Temporary files': 'Critical' }],
    ['memory hold', report([root], { current_holds: { restoring: false, held: [['memory', 'memory']] } }),
      ['New work is on hold: memory is low'], { 'Main disk': 'OK' }],
    ['an exception for the memory, before its level', report([root], { readings: [stored(root, 0), memory],
      current_holds: { restoring: false, held: [], excepted: [{ id: 'x', source_key: 'memory', reason: 'memory', expires_at: ago(-4) }] } }),
      ['Memory is low', 'An admin lets new work start anyway.'], { 'Main disk': 'OK' }],
    ['fast growth', report([root], { current_levels: [level(root, 'growth', 'warning')] }),
      ['The main disk fills unusually fast', 'New work continues.'], { 'Main disk': 'Warning' }],
    ['a critical level that holds nothing', report([windows], { current_levels: [level(windows, 'free_space', 'critical')] }),
      ['The Windows drive is almost full', 'does not hold new work'], { 'Windows drive': 'Critical' }],
    ['after a start', report([root], { current_holds: { restoring: true, held: [] } }),
      ['The factory reads the host after a start', 'New work waits until then.'], { 'Main disk': 'OK' }],
    ['an unreadable disk', report([root, unreadable]),
      ['One disk cannot be read', 'Unknown never counts as healthy.'], { 'Temporary files': 'Unknown' }],
    ['two unreadable folders with the same kind of name', report([root, unreadable, { ...unreadable, folders: [['system', '/tmp']] }]),
      ['Some disks cannot be read', '/var/tmp, /tmp cannot be read.'],
      { 'Temporary files (/var/tmp)': 'Unknown', 'Temporary files (/tmp)': 'Unknown' }],
    ['a Windows drive that is not known', report([root, { key: null, unknown: true, folders: [['windows_drive', null as unknown as string]] }],
      { readings: [stored(root, 0)] }), ['One disk cannot be read', 'windows drive cannot be read.'], { 'Windows drive': 'Unknown' }],
    ['old readings', report([root], { current_readings: null, readings: [stored(root, 7 / 60)] }),
      ['The state of the host is not known', 'The last reading is 7 minutes old.'], { 'Main disk': 'Out of date' }],
    ['no reading yet', report([], { current_readings: null }),
      ['The factory has not read the host yet'], {}],
    ['a report that left disks out', report([root], { left_out: { readings: 40, series: 2 } }),
      ['The page does not show the whole host'], { 'Main disk': 'OK' }],
  ] as [string, unknown, string[], Record<string, string>, { skew?: number; dated?: boolean | string; delay?: number }?][])('states %s', async (_, body, texts, chips, clock) => {
    skew = clock?.skew ?? 0; dated = clock?.dated ?? true; delay = clock?.delay ?? 0
    vi.setSystemTime(NOW + skew)
    serve(() => body)
    open()
    await pass(delay)
    for (const text of texts) expect(band()).toHaveTextContent(text)
    if (!texts[0].endsWith('healthy')) expect(band()).not.toHaveTextContent(/is healthy|are healthy/)
    for (const [name, chip] of Object.entries(chips)) expect(within(disk(name)).getByTestId('host-chip')).toHaveTextContent(chip)
  })

  it('refuses members and unresolved identities before it reads the host', async () => {
    const { requests } = serve(() => report([root]))
    auth.role = 'member'
    const view = open()
    await pass(0)
    expect(screen.getByRole('alert')).toHaveTextContent('Only an admin')
    expect(requests).toEqual([])
    expect(flattenNav({ role: 'member' }).some(link => link.href === '/host')).toBe(false)
    expect(flattenNav({ role: 'admin' }).some(link => link.href === '/host')).toBe(true)
    view.unmount()
    auth.role = null; auth.rolePending = true
    open()
    await pass(0)
    expect(requests).toEqual([])
  })

  it('opens the 48 hours of one disk as a chart and as a table', async () => {
    serve(() => report([root], { step_seconds: 1800, readings: [stored(root, 30, 630), stored(root, 24, 621), stored(root, 1, 612.3), stored(root, 0)] }))
    open()
    await pass(0)
    expect(within(disk('Main disk')).getByText('Used space: +9 GiB in 24 h')).toBeInTheDocument()
    const details = screen.getByRole('button', { name: 'Details: Main disk' })
    expect(details).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(details)
    expect(details).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByRole('heading', { name: /worst value of each half hour/ })).toBeInTheDocument()
    expect(screen.getByRole('img', { name: 'Free space of Main disk, last 48 hours' })).toBeInTheDocument()
    expect(screen.getByText('Files that can still be made').parentElement).toHaveTextContent('5 million')
    fireEvent.click(screen.getByRole('button', { name: 'Show as table' }))
    const rows = within(screen.getByRole('table')).getAllByRole('row').map(row => row.textContent)
    expect(rows).toHaveLength(12)
    expect(rows[1]).toContain('No reading')  // 48 hours ago: before the first reading
    expect(rows.filter(row => row?.includes('621 GiB'))).toHaveLength(1)
    expect(rows[11]).toContain('612 GiB')
  })

  it('starts new work despite one problem after a confirmation, and ends that again', async () => {
    const button = (name: string) => screen.queryByRole('button', { name })
    const start = 'Start new work anyway: The disk for temporary files is almost full'
    const end = 'End now: The disk for temporary files is almost full'
    const excepted = [{ id: 'one', source_key: '8:2', reason: 'free_space', expires_at: ago(-4) }]
    const holds = (held: string[][], more: unknown[] = [], restoring = false) =>
      report([root, full], { current_levels: [level(full, 'free_space', 'critical')], current_holds: { restoring, held, excepted: more } })
    const both = [['8:2', 'free_space'], ['memory', 'memory']]
    let body: unknown = holds(both), answer = () => jsonResponse({}, 201)
    const writes: string[] = []
    fixtureFetch((path, _query, init) => {
      if (init?.method && init.method !== 'GET') {
        writes.push(`${init.method} ${path} ${init.body ?? ''}`)
        return answer()
      }
      if (path === 'health/host/settings') return jsonResponse(limits)
      return body instanceof Response ? body : new Response(JSON.stringify(body), { headers: { Date: new Date().toUTCString() } })
    })
    open()
    await pass(0)
    expect(button('Start new work anyway: Memory is low')).toBeEnabled()
    fireEvent.click(button(start)!)
    expect(screen.getByRole('alertdialog')).toHaveTextContent('for 4 hours at most')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(writes).toEqual([])

    fireEvent.click(button(start)!)
    body = holds([both[1]], excepted)
    fireEvent.click(screen.getByRole('button', { name: 'Start new work' }))
    expect(screen.getByRole('button', { name: start, hidden: true })).toBeDisabled()  // until the next report
    await pass(0)
    expect(writes).toEqual(['POST health/host/exceptions {"source_key":"8:2","reason":"free_space"}'])
    expect(band()).toHaveTextContent('New work is on hold: memory is low')
    expect(screen.getByRole('group', { name: 'Problems that hold new work' })).toHaveTextContent('New work starts anyway until')

    answer = () => jsonResponse({ detail: 'This exception does not run any more.' }, 404)
    body = holds(both)
    fireEvent.click(button(end)!)
    await pass(0)
    expect(writes[1]).toBe('DELETE health/host/exceptions/one ')
    expect(screen.getByText('This exception does not run any more.')).toHaveAttribute('role', 'alert')
    expect(button(start)).toBeEnabled()

    for (const next of [holds(both, [], true), jsonResponse({ detail: 'database is not available' }, 503)]) {
      body = next  // a restore, and a read that failed: no action on what is not known
      fireEvent.click(screen.getByRole('button', { name: 'Reload' }))
      await pass(0)
      expect(button(start)).toBeNull()
    }
  })

  it('reads again only a bounded report, and never shows an old or failed read as healthy', async () => {
    let body: unknown = report([root])
    const { requests } = serve(() => body)
    const reads = () => requests.filter(request => request.path === 'health/host').length
    const view = open()
    await pass(0)
    await pass(170_000)
    expect(reads()).toBe(1)  // the report without bounds is large: only the Reload button reads it again
    expect(band()).toHaveTextContent('This page is out of date')
    // A browser clock that is set back after the read does not make the values young again.
    fireEvent.click(screen.getByRole('button', { name: 'Reload' }))
    await pass(0)
    expect(band()).toHaveTextContent('The disks are healthy')
    vi.setSystemTime(Date.now() - 3600_000)
    skew -= 3600_000
    await pass(170_000)
    expect(band()).toHaveTextContent('This page is out of date')
    view.unmount()

    body = report([root], { step_seconds: 1800 })
    open()
    await pass(0)
    expect(band()).toHaveTextContent('The disks are healthy')
    await pass(61_000)
    expect(reads()).toBe(4)
    body = jsonResponse({ detail: 'database is not available' }, 503)
    await pass(60_000)
    expect(band()).toHaveTextContent('The host report could not be read')
    expect(band()).not.toHaveTextContent('healthy')
    expect(disk('Main disk')).toBeInTheDocument()  // the old values stay, marked as old
    expect(within(disk('Main disk')).getByTestId('host-chip')).toHaveTextContent('Out of date')
    fireEvent.click(screen.getByRole('button', { name: 'Details: Main disk' }))
    expect(screen.getByText('Held new work').parentElement).toHaveTextContent('Not known')
    body = report([root], { step_seconds: 1800 })
    fireEvent.click(screen.getByRole('button', { name: 'Reload' }))
    await pass(0)
    expect(band()).toHaveTextContent('The disks are healthy')
    expect(screen.getByText('Held new work').parentElement).toHaveTextContent('Not now')
  })
})

describe('Host page, memory, response, time away and sign of life', () => {
  const row = (name: string) => screen.getByRole('group', { name })
  const section = (name: string) => screen.getByRole('region', { name })
  const point = (kind: string, values: object | null, minutes = 0, key = kind) =>
    ({ source_key: key, kind, observed_at: ago(minutes / 60), values })
  const gib = (free: number, total: number) => ({ free_bytes: free * GIB, total_bytes: total * GIB })
  const memoryRows = [point('memory', gib(9.9, 15)), point('swap', gib(2.1, 4)), point('shm', gib(2.8, 7.7))]
  const answers = (p95: number | null, minutes = 0) =>
    point('response', { requests: 40, max_minute_p95_ms: p95, max_ms: 2000, loop_delay_max_ms: 50 }, minutes)
  const mail = (calls: number, timeouts: number, minutes: number) =>
    point('mail_call_counts', { calls, timeouts }, minutes, 'agent-mail')
  const gap = (id: number, kind: string, endedHoursAgo: number, minutes: number) =>
    ({ id, kind, started_at: ago(endedHoursAgo + minutes / 60), ended_at: ago(endedHoursAgo) })
  const show = async (extra: Record<string, unknown>) => {
    serve(() => report([root], extra))
    open()
    await pass(0)
  }

  it.each([
    ['low memory that holds, high swap use and files in memory', { readings: [stored(root, 0), ...memoryRows],
      current_levels: [{ source_key: 'swap', reason: 'swap', level: 'warning', started_at: ago(1) }],
      current_holds: { restoring: false, held: [['memory', 'memory']] } },
    { Memory: ['9.9 GiB free of 15 GiB', 'Critical'], Swap: ['2.1 GiB free of 4 GiB', 'Warning'],
      'Files in memory': ['2.8 GiB free of 7.7 GiB', '4.9 GiB of files use memory', 'OK'] }],
    ['memory that cannot be read, and no swap', { readings: [stored(root, 0), point('memory', null)] },
      { Memory: ['Cannot be read', 'Unknown'] }],
    ['the latest sample, beside the worst one of its half hour', { readings: [stored(root, 0),
      { ...point('memory', gib(1, 15), 20), latest: { observed_at: ago(0), values: gib(9, 15) } }] },
    { Memory: ['9 GiB free of 15 GiB', 'OK'] }],
    ['memory that was last read long ago', { readings: [stored(root, 0), point('memory', gib(9, 15), 5)] },
      { Memory: ['Out of date'] }],
    ['an exception before the level is confirmed', { readings: [stored(root, 0), point('memory', gib(2, 15))],
      current_holds: { restoring: false, held: [], excepted: [{ id: 'one', source_key: 'memory', reason: 'memory', expires_at: ago(-4) }] } },
    { Memory: ['Warning', 'an admin made an exception'] }],
    ['an exception with a confirmed level', { readings: [stored(root, 0), point('memory', gib(2, 15))],
      current_levels: [{ source_key: 'memory', reason: 'memory', level: 'critical', started_at: ago(1) }],
      current_holds: { restoring: false, held: [], excepted: [{ id: 'one', source_key: 'memory', reason: 'memory', expires_at: ago(-4) }] } },
    { Memory: ['Critical', 'an admin made an exception'] }],
  ])('shows memory: %s', async (_case, extra, rows: Record<string, string[]>) => {
    await show(extra)

    for (const [name, texts] of Object.entries(rows)) for (const text of texts) expect(row(name)).toHaveTextContent(text)
    expect(screen.queryByRole('group', { name: 'Swap' }) !== null).toBe('Swap' in rows)
  })

  it.each([
    ['an unknown total', [point('memory', { free_bytes: 8 * GIB, total_bytes: null })], 'Memory', '8 GiB free, total not known', 'The memory is not fully known'],
    ['swap that cannot be read', [point('memory', gib(9, 15)), point('swap', null)], 'Swap', 'Cannot be read', 'The swap cannot be read'],
    ['a memory time ahead of the server', [point('memory', gib(9, 15), -30)], 'Memory', 'Unknown', 'The memory cannot be read'],
  ])('never calls a host healthy with %s', async (_case, readings, name, text, title) => {
    await show({ readings: [stored(root, 0), ...readings] })

    expect(row(name)).toHaveTextContent(text)
    expect(row(name)).toHaveTextContent('Unknown')
    expect(band()).toHaveTextContent(title)
    expect(band()).not.toHaveTextContent(/is healthy|are healthy/)
  })

  it('shows the response values as recorded only, with a chart and a table', async () => {
    await show({ readings: [stored(root, 0), answers(1800, 90), answers(800), mail(400, 40, 90), mail(500, 1, 30), mail(260, 2, 1)] })

    expect(row('Answer time')).toHaveTextContent('0.8 s')
    expect(row('Answer time')).toHaveTextContent('Highest minute of the last half hour')
    expect(row('Delay inside the controller')).toHaveTextContent('0.05 s')
    expect(row('Agent calls that timed out')).toHaveTextContent('0.4%')
    expect(row('Agent calls that timed out')).toHaveTextContent('3 of 760 in the last two half hours')
    for (const name of ['Answer time', 'Delay inside the controller']) expect(row(name)).toHaveTextContent('Recorded')

    fireEvent.click(within(row('Answer time')).getByRole('button', { name: 'Details: Answer time' }))
    expect(screen.getByRole('img', { name: 'Answer time, last 48 hours, large' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Show as table' }))
    expect(screen.getByRole('table', { name: 'Answer time' })).toHaveTextContent('0.8 s')
  })

  it('says that no response value is recorded yet', async () => {
    await show({})

    for (const name of ['Answer time', 'Delay inside the controller', 'Agent calls that timed out']) {
      expect(row(name)).toHaveTextContent('Not recorded yet')
    }
  })

  const restart = { gaps: [gap(3, 'sleep', 1, 3), gap(2, 'computer', 2, 788), gap(1, 'controller', 31 * 24, 60)],
    gap_teams: [{ gap_id: 2, preset_id: 7, needs_start: true, reminder: null }] }

  it('says after a restart of the computer which team is not started, and lists the time away', async () => {
    await show({ ...restart, readings: [stored(root, 0), memory] })

    expect(band()).toHaveTextContent('The factory was away for 13 hours')
    expect(band()).toHaveTextContent('The computer restarted.')
    expect(band()).toHaveTextContent('The team Product is not started yet.')
    expect(within(band()).getByRole('link', { name: 'Open the team Product to start it' })).toHaveAttribute('href', '/teams/7')
    expect(within(section('Time away')).getAllByRole('listitem')).toHaveLength(1)
    expect(section('Time away')).toHaveTextContent('13 h 8 min')
    expect(section('Time away')).toHaveTextContent('the computer restarted')
  })

  it.each([
    ['no listed team needs a start', { left_out: { waiting_teams: 1 } }, 'The page does not show all teams after the restart'],
    ['a listed team needs a start too', { ...restart, left_out: { waiting_teams: 1 } }, 'The factory was away for 13 hours'],
  ])('claims no healthy state when the report leaves out a team that waits and %s', async (_case, extra, title) => {
    await show({ ...extra, readings: [stored(root, 0), memory] })

    expect(band()).toHaveTextContent(title)
    expect(band()).toHaveTextContent('The report does not show all teams that wait after the restart.')
    expect(band()).not.toHaveTextContent('healthy')
    expect(within(band()).queryAllByRole('link')).toHaveLength('gaps' in extra ? 1 : 0)
  })

  it('keeps a hold in the first place after an outage', async () => {
    await show({ ...restart, current_holds: { restoring: false, held: [['memory', 'memory']] } })

    expect(band()).toHaveTextContent('New work is on hold: memory is low')
    expect(band()).toHaveTextContent('The team Product is not started yet.')
  })

  it.each([
    ['a factory that does not say', undefined, ['Not known']],
    ['no address', { set: false, sent_at: null }, ['Not set up', 'Set up the sign of life']],
    ['nothing sent yet', { set: true, sent_at: null }, ['Not sent yet']],
    ['a sign two minutes ago', { set: true, sent_at: ago(2 / 60) }, ['Sent 2 minutes ago']],
    ['no sign for twenty minutes', { set: true, sent_at: ago(20 / 60) }, ['Not sent for 20 minutes']],
    ['a time ahead of the server', { set: true, sent_at: ago(-0.5) }, ['Not known', 'ahead of the server clock']],
  ])('tells the state of the sign of life: %s', async (_case, state, texts: string[]) => {
    await show({ sign_of_life: state })

    for (const text of texts) expect(section('Sign of life')).toHaveTextContent(text)
  })

  it.each([{ set: true, sent_at: ago(1 / 60) }, { set: false, sent_at: null }])('shows no new section as current when the page is old: %o', async (sign) => {
    const replies = [report([root], { step_seconds: 1800, readings: [stored(root, 0), ...memoryRows, answers(800), mail(10, 0, 1)],
      sign_of_life: sign })]
    serve(() => replies.shift() ?? jsonResponse({ detail: 'later' }, 500))
    open()
    await pass(0)
    await pass(60_000)

    for (const name of ['Memory', 'Swap', 'Files in memory', 'Answer time', 'Delay inside the controller', 'Agent calls that timed out']) {
      expect(row(name)).toHaveTextContent('Out of date')
    }
    expect(section('Sign of life')).toHaveTextContent('Out of date')
  })
})
