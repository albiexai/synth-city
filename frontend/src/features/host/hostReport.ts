import { apiClient, apiFetch } from '@/lib/api'
import { parseServerTime } from '@/lib/serverTime'

type Space = { free_bytes: number; total_bytes: number; free_files: number | null; total_files: number | null; read_only: boolean }
type Folder = [role: string, path: string | null]
type Sample = { observed_at: string; values: (Space & { main?: boolean; folders?: Folder[] }) | null }
/** `needs_start` is the rule of the server: the team is not started after the restart, and is in use (#3454). */
type Gap = { id: number; kind: string; started_at: string; ended_at: string }
type GapTeam = { gap_id: number; preset_id: number; needs_start?: boolean; reminder: string | null }
/** `latest`: in a bounded report (#3687) `values` is the worst sample of a half hour, and the newest point of a
 * series has the latest one beside it. */
export type Stored = Sample & { source_key: string; kind: string; latest?: Sample }
type Current = { source_key: string | null; main: boolean; folders: Folder[]; values: Space | null }
type Level = { source_key: string; reason: string; level: string; started_at: string }
type Excepted = { id: string; source_key: string; reason: string; expires_at: string }
export type HostReport = {
  readings: Stored[]
  current_readings: Current[] | null
  current_levels: Level[]
  /** `excepted`: an admin lets new work start despite these problems (#3705). An older factory does not send it. */
  current_holds: { restoring: boolean; held: [source: string, reason: string][]; excepted?: Excepted[] }
  /** Both only in a bounded report (#3687). */
  step_seconds?: number
  left_out?: Record<string, number>
  gaps?: Gap[]
  gap_teams?: GapTeam[]
  /** Only if an address is set, and when a sign last got through to it (#3723). */
  sign_of_life?: { set: boolean; sent_at: string | null }
}

export type Tone = 'ok' | 'warning' | 'critical' | 'unknown'
export type Point = { at: number; value: number | null }
export type Disk = {
  key: string; name: string; phrase: string; folders: string; space: Space | null
  chip: { tone: Tone; text: string }
  series: Point[]; trend: string; lastHour: string | null; day: string | null
  heldSince: number | null; held: string; lastKnown: string | null
}
/** A problem that holds new work, or that would without its exception. */
export type Problem = { source: string; reason: string; sentence: string; exception: { id: string; until: number } | null }
export type HostState = { tone: Tone; title: string; lines: string[]; teams?: { id: number; name: string }[] }

/** The reader reads every minute. After this time a value is old (host_reader.STALE_SECONDS). */
export const STALE_MS = 150_000
/** A time of the server can be ahead of its own `Date` header by that header's precision, not by more. */
export const AHEAD_MS = 2000
const HOUR = 3600_000
export const GIB = 1024 ** 3
export const amount = (value: number) => value.toLocaleString(undefined, { maximumFractionDigits: value >= 10 ? 0 : 1 })
export const clockTime = (at: number) => new Date(at).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
export const moment = (at: number) => `${new Date(at).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })}, ${clockTime(at)}`
/** A folder without a known path is told by its role. */
const folderText = ([role, path]: Folder) => path ?? role.replace(/_/g, ' ')
const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1)
export const when = (value: string) => parseServerTime(value).getTime()

/** `serverAt`: when the server sent the answer, by its own clock; null when the answer does not say. */
export async function readHostReport(signal: AbortSignal) {
  const response = await apiFetch('health/host', { signal, cache: 'no-store' })
  if (!response.ok) throw new Error(`The host report answered ${response.status}.`)
  // Ages are judged by the clock of the server: a browser clock can be wrong by any amount.
  const sent = Date.parse(response.headers.get('date') ?? '')
  return { report: await response.json() as HostReport, serverAt: Number.isNaN(sent) ? null : sent }
}

export const startException = (source: string, reason: string) =>
  apiClient('health/host/exceptions', { method: 'POST', body: JSON.stringify({ source_key: source, reason }) })
export const endException = (id: string) => apiClient(`health/host/exceptions/${id}`, { method: 'DELETE' })

/** The newest sample of one series, oldest first: the latest one of a bounded report, else the last point. */
export function latestOf(series: Stored[]): Sample | undefined {
  return series.find(point => point.latest)?.latest ?? series.at(-1)
}

function names(key: string, main: boolean, folders: Folder[]) {
  if (key.startsWith('windows:') || folders.some(([role]) => role === 'windows_drive')) return { name: 'Windows drive', phrase: 'the Windows drive' }
  if (main) return { name: 'Main disk', phrase: 'the main disk' }
  if (folders.length && folders.every(([role]) => role === 'system')) return { name: 'Temporary files', phrase: 'the disk for temporary files' }
  const first = folders.length ? folderText(folders[0]) : key
  return { name: first, phrase: `the disk of ${first}` }
}

/** The change of the used space over the last `span`, or over the recorded time when that is shorter. */
function change(series: Point[], total: number, span: number) {
  const known = series.filter((point): point is { at: number; value: number } => point.value !== null)
  const last = known.at(-1)
  if (!last || !total) return null
  const first = [...known].reverse().find(point => point.at <= last.at - span) ?? known[0]
  const hours = Math.round((last.at - first.at) / HOUR)
  if (hours < 1) return null
  const used = (first.value - last.value) / GIB
  return { hours, text: `${used < 0 ? '−' : '+'}${amount(Math.abs(used))} GiB` }
}

function diskViews(report: HostReport, old: boolean): Disk[] {
  const stored = new Map<string, Stored[]>()
  for (const reading of report.readings) {
    if (reading.kind !== 'disk') continue
    const list = stored.get(reading.source_key)
    if (list) list.push(reading)
    else stored.set(reading.source_key, [reading])
  }
  for (const list of stored.values()) list.sort((a, b) => when(a.observed_at) - when(b.observed_at))
  // Without a current reading, the newest stored one of each disk is all there is.
  const rows = report.current_readings?.map(row => ({ ...row, key: row.source_key ?? `folder:${row.folders[0]?.[1] || row.folders[0]?.[0]}` }))
    ?? [...stored].map(([key, list]) => {
      const values = latestOf(list)!.values
      return { key, main: values?.main ?? false, folders: values?.folders ?? [], values }
    })
  const views = rows.map((row): Disk => {
    const history = stored.get(row.key) ?? []
    const series = history.map(reading => ({ at: when(reading.observed_at), value: reading.values?.free_bytes ?? null }))
    const levels = report.current_levels.filter(level => level.source_key === row.key)
    const since = levels.find(level => report.current_holds.held.some(([source, reason]) => source === row.key && reason === level.reason))?.started_at
    const chip: Disk['chip'] = old ? { tone: 'unknown', text: 'Out of date' }
      : levels.some(level => level.level === 'critical') ? { tone: 'critical', text: 'Critical' }
      : !row.values ? { tone: 'unknown', text: 'Unknown' }
      : levels.length ? { tone: 'warning', text: 'Warning' }
      : { tone: 'ok', text: 'OK' }
    const total = row.values?.total_bytes ?? 0
    const day = change(series, total, 24 * HOUR)
    const newest = latestOf(history)
    const known = newest?.values ? newest : [...history].reverse().find(reading => reading.values)
    // An old or partial read cannot say that a disk holds nothing now.
    const holds = report.current_holds.held.some(([source]) => source === row.key)
    const from = since ? `since ${clockTime(when(since))}` : 'yes'
    const unsure = old || report.current_holds.restoring || (report.left_out?.current_holds ?? 0) > 0
    return {
      key: row.key, ...names(row.key, row.main, row.folders), space: row.values, chip, series,
      folders: row.folders.map(folderText).join(', '),
      trend: day ? `Used space: ${day.text} in ${day.hours} h` : '',
      day: day && day.hours >= 24 ? day.text : null,
      lastHour: change(series, total, HOUR)?.text ?? null,
      heldSince: since ? when(since) : null,
      held: holds ? (old ? `At the last read: ${from}` : from.replace(/^./, first => first.toUpperCase())) : unsure ? 'Not known' : 'Not now',
      lastKnown: !row.values && known?.values
        ? `Last reading at ${clockTime(when(known.observed_at))}: ${amount(known.values.free_bytes / GIB)} GiB free` : null,
    }
  })
  // Several folders of one kind can each be a disk of their own: the folder then tells them apart.
  return views.map(disk => views.every(other => other === disk || other.name !== disk.name) ? disk
    : { ...disk, name: `${disk.name} (${disk.folders})`, phrase: `${disk.phrase} (${disk.folders})` })
}

const critical: Record<string, string> = {
  free_space: 'is almost full', free_files: 'has almost no file space left', read_only: 'is read-only', growth: 'will be full soon',
}
const warning: Record<string, string> = {
  free_space: 'is low on space', free_files: 'is low on file space', growth: 'fills unusually fast',
}

function problem(disks: Disk[], source: string, reason: string, words: Record<string, string>) {
  if (reason === 'memory') return { sentence: 'memory is low', detail: '' }
  if (reason === 'swap') return { sentence: 'swap use is high', detail: '' }
  const disk = disks.find(item => item.key === source)
  const space = disk?.space
  return {
    sentence: `${disk?.phrase ?? 'a disk'} ${words[reason] ?? 'has a problem'}`,
    detail: space ? `${amount(space.free_bytes / GIB)} GiB free of ${amount(space.total_bytes / GIB)} GiB in ${disk.folders}.` : '',
  }
}

function holdState(report: HostReport, disks: Disk[]): HostState {
  const held = report.current_holds.held
  const found = held.map(([source, reason]) => problem(disks, source, reason, critical))
  const lines = found.length === 1 ? [found[0].detail] : found.map(item => `${capital(item.sentence)}. ${item.detail}`)
  if (held.some(([, reason]) => reason === 'read_only')) {
    lines.push('Making space does not help a read-only disk: check that disk first.', 'Work that is already running can fail when it writes.')
  } else lines.push('Work that is already running continues.')
  lines.push('New work starts again 5 minutes after the problem ends.')
  return {
    tone: 'critical', lines: lines.filter(Boolean),
    title: found.length === 1 ? `New work is on hold: ${found[0].sentence}` : `New work is on hold for ${found.length} reasons`,
  }
}

function exceptedState(report: HostReport, disks: Disk[], excepted: Excepted[]): HostState {
  const found = excepted.map(item => problem(disks, item.source_key, item.reason, critical))
  return { tone: 'warning', title: found.length === 1 ? capital(found[0].sentence) : `The host has ${found.length} problems`,
    lines: [...found.map(item => item.detail), 'An admin lets new work start anyway.', report.current_readings ? '' : 'The last reading is old.'].filter(Boolean) }
}

function problemsOf(report: HostReport, disks: Disk[]): Problem[] {
  const { restoring, held, excepted = [] } = report.current_holds
  const view = (source: string, reason: string, exception: Problem['exception']) =>
    ({ source, reason, sentence: capital(problem(disks, source, reason, critical).sentence), exception })
  return restoring ? [] : [...held.map(([source, reason]) => view(source, reason, null)),
    ...excepted.map(item => view(item.source_key, item.reason, { id: item.id, until: when(item.expires_at) }))]
}

export function age(ms: number) {
  const minutes = Math.max(1, Math.round(ms / 60_000))
  return minutes < 120 ? `${minutes} minute${minutes === 1 ? '' : 's'}` : `${Math.round(minutes / 60)} hours`
}

const LEFT_OUT = 'The report left some disks, folders or levels out.'
// `readings` also counts the samples that went into one bin, so it is not a missing part.
const leftOut = (report: HostReport) => ['series', 'current_readings', 'current_folders', 'current_levels', 'current_holds']
  .some(name => (report.left_out?.[name] ?? 0) > 0)

/** The first lines of the page. Only a complete, current report without a level says "healthy". */
function hostState(report: HostReport, disks: Disk[], now: number | null): HostState {
  const { restoring, held, excepted = [] } = report.current_holds
  const times = report.readings.filter(reading => reading.kind === 'disk').map(reading => when((reading.latest ?? reading).observed_at))
  const newest = times.length ? Math.max(...times) : null
  const unreadable = report.current_readings ? disks.filter(disk => !disk.space) : []
  const unread = unreadable.length ? [`${unreadable.map(disk => disk.folders).join(', ')} cannot be read.`,
    'Unknown never counts as healthy. It starts no hold and ends none.'] : []
  if (restoring) {
    return { tone: 'unknown', title: 'The factory reads the host after a start',
      lines: ['New work waits until then.', ...(held.length ? holdState(report, disks).lines : [])] }
  }
  if (held.length) {
    const state = holdState(report, disks)
    if (!report.current_readings) state.lines.push('The last reading is old.')
    return { ...state, lines: [...state.lines, ...unread] }
  }
  if (excepted.length) {
    const state = exceptedState(report, disks, excepted)
    return { ...state, lines: [...state.lines, ...unread] }
  }
  if (!report.current_readings) {
    if (newest === null) return { tone: 'unknown', title: 'The factory has not read the host yet', lines: ['Unknown never counts as healthy.'] }
    return { tone: 'unknown', title: 'The state of the host is not known',
      lines: [now === null ? 'The last reading is old.' : `The last reading is ${age(now - newest)} old.`, 'Unknown never counts as healthy. It starts no hold and ends none.'] }
  }
  const worst = report.current_levels.find(level => level.level === 'critical') ?? null
  if (worst) {
    const found = problem(disks, worst.source_key, worst.reason, critical)
    return { tone: 'warning', title: capital(found.sentence),
      lines: [found.detail, 'This problem does not hold new work now.', ...unread].filter(Boolean) }
  }
  if (unreadable.length) {
    return { tone: 'unknown', title: unreadable.length === 1 ? 'One disk cannot be read' : 'Some disks cannot be read', lines: unread }
  }
  const first = report.current_levels[0]
  if (first) {
    const found = problem(disks, first.source_key, first.reason, warning)
    return { tone: 'warning', title: capital(found.sentence), lines: [found.detail, 'New work continues.'].filter(Boolean) }
  }
  if (leftOut(report)) return { tone: 'unknown', title: 'The page does not show the whole host', lines: [LEFT_OUT] }
  const memory = latestOf(report.readings.filter(reading => reading.kind === 'memory')
    .sort((a, b) => when(a.observed_at) - when(b.observed_at)))
  if (!memory) return { tone: 'ok', title: 'The disks are healthy', lines: ['No disk holds new work. The report has no memory reading.'] }
  // Against the server clock: two old times can agree with each other.
  const since = now === null ? 0 : now - when(memory.observed_at)
  const swap = latestOf(report.readings.filter(reading => reading.kind === 'swap'))
  const unsure = !memory.values || since >= STALE_MS || since < -AHEAD_MS ? 'The memory cannot be read'
    : memory.values.free_bytes == null ? 'The memory cannot be read'
      : memory.values.total_bytes == null ? 'The memory is not fully known'
        : swap && !swap.values ? 'The swap cannot be read' : null
  if (unsure) return { tone: 'unknown', title: unsure, lines: ['Unknown never counts as healthy.'] }
  return { tone: 'ok', title: 'The host is healthy', lines: ['Nothing holds new work.'] }
}

/** What is known of the read behind a view. `elapsed`: the time since it was asked for. */
export type Read = { serverAt: number | null; readAt: number; elapsed: number; failed: boolean }

/** `problems`: only a current read offers them, because each one has an action. */
export function hostView(report: HostReport, { serverAt, readAt, elapsed, failed }: Read): { state: HostState; disks: Disk[]; problems: Problem[] } {
  const aged = elapsed > STALE_MS
  const disks = diskViews(report, failed || aged || !report.current_readings)
  if (!failed && !aged) {
    let state = hostState(report, disks, serverAt === null ? null : serverAt + elapsed)
    // Without the server's time, the age of a value is not known: that is not healthy.
    if (serverAt === null && state.tone === 'ok') {
      state = { tone: 'unknown', title: 'The state of the host is not known', lines: ['The age of the report cannot be checked.'] }
    }
    // A hold or a level does not take away that a part of the host is not shown.
    if (leftOut(report) && !state.lines.includes(LEFT_OUT)) state.lines.push(LEFT_OUT)
    return { state, disks, problems: problemsOf(report, disks) }
  }
  const lines = [failed ? 'The host report could not be read.' : 'Select Reload to read the host again.',
    `The values below are from ${clockTime(serverAt ?? readAt)}.`]
  if (report.current_holds.held.length) lines.push('At that time, new work was on hold.')
  if (leftOut(report)) lines.push(LEFT_OUT)
  return { disks, problems: [], state: { tone: 'unknown', title: failed ? 'The state of the host is not known' : 'This page is out of date', lines } }
}
