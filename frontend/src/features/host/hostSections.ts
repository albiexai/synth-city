import { CircleCheck, CircleDot, CircleHelp, OctagonAlert, TriangleAlert } from 'lucide-react'
import type { Chart } from './FreeSpaceChart'
import { age, AHEAD_MS, amount, clockTime, GIB, latestOf, moment, STALE_MS, when, type HostReport, type HostState, type Stored, type Tone } from './hostReport'

export const tones = {
  ok: { Icon: CircleCheck, icon: 'text-success', card: '' },
  warning: { Icon: TriangleAlert, icon: 'text-warning', card: 'border-warning' },
  critical: { Icon: OctagonAlert, icon: 'text-destructive', card: 'border-2 border-destructive' },
  unknown: { Icon: CircleHelp, icon: 'text-muted-foreground', card: '' },
  // Recorded only: no limit judges the value, so it is neither OK nor a warning.
  recorded: { Icon: CircleDot, icon: 'text-muted-foreground', card: '' },
} satisfies Record<Tone | 'recorded', object>

export type Chip = { tone: keyof typeof tones; text: string }
export type Row = { name: string; what: string; value: string; note: string; chip: Chip; column: string; chart: Chart }

/** `old`: the page itself is not current. `now`: the server time, or null when the answer does not say it. */
export type At = { old: boolean; now: number | null }

const OUT_OF_DATE: Chip = { tone: 'unknown', text: 'Out of date' }
const UNKNOWN: Chip = { tone: 'unknown', text: 'Unknown' }

const seriesOf = (report: HostReport, kind: string) => report.readings.filter(reading => reading.kind === kind)
  .sort((a, b) => when(a.observed_at) - when(b.observed_at))
/** Values of the kinds that are not disks have their own fields. */
const numbers = (values: unknown) => (values ?? null) as Record<string, number | null> | null
const lineOf = (series: Stored[], value: (values: Record<string, number | null>) => number | null) => series.map(reading => {
  const values = numbers(reading.values)
  return { at: when(reading.observed_at), value: values ? value(values) : null }
})
const chartOf = (name: string, series: Chart['series'], per: number, format: Chart['format'], suffix?: string): Chart =>
  ({ series, per, format, suffix, labels: [`${name}, last 48 hours`, `${name}, last 48 hours, large`] })
/** Null when the age cannot be judged, else the chip that an old value gets. */
const aged = (observed: string, { old, now }: At): Chip | null =>
  old ? OUT_OF_DATE : now === null || when(observed) - now > AHEAD_MS ? UNKNOWN : now - when(observed) >= STALE_MS ? OUT_OF_DATE : null

function memoryRow(report: HostReport, at: At, kind: string, name: string, what: string): Row {
  const series = seriesOf(report, kind)
  const sample = latestOf(series)
  const values = numbers(sample?.values)
  // Files in memory are also a watched folder: a level of its disk counts for this row.
  const sources = kind !== 'shm' ? [kind]
    : (report.current_readings ?? []).filter(row => row.folders.some(([, path]) => path === '/dev/shm')).map(row => row.source_key)
  const levels = report.current_levels.filter(level => sources.includes(level.source_key)).map(level => level.level)
  const unsure = report.current_holds.restoring || ['current_levels', 'current_holds'].some(list => (report.left_out?.[list] ?? 0) > 0)
  // An exception is not a hold and not a level: the problem stays, and new work starts despite it.
  const excepted = (report.current_holds.excepted ?? []).some(exception => sources.includes(exception.source_key))
  const free = values?.free_bytes ?? null, total = values?.total_bytes ?? null
  const chip: Chip = (sample && aged(sample.observed_at, at))
    ?? (levels.includes('critical') || report.current_holds.held.some(([source]) => sources.includes(source)) ? { tone: 'critical', text: 'Critical' }
      : levels.length || excepted ? { tone: 'warning', text: 'Warning' }
        : free === null || total === null || unsure ? UNKNOWN : { tone: 'ok', text: 'OK' })
  const gib = (bytes: number) => `${amount(bytes / GIB)} GiB`
  return {
    name, what, chip, column: 'Free',
    value: free === null ? sample ? 'Cannot be read' : 'Not recorded yet'
      : total === null ? `${gib(free)} free, total not known` : `${gib(free)} free of ${gib(total)}`,
    note: [kind === 'shm' && free !== null && total !== null ? `${gib(total - free)} of files use memory` : '',
      excepted ? 'New work starts despite this problem: an admin made an exception.' : ''].filter(Boolean).join('. '),
    chart: chartOf(name, lineOf(series, value => value.free_bytes), GIB, gib, ' free'),
  }
}

/** A machine without swap records no swap, and then has no row for it. */
export function memoryRows(report: HostReport, at: At): Row[] {
  const has = (kind: string) => report.readings.some(reading => reading.kind === kind)
  return [
    memoryRow(report, at, 'memory', 'Memory', 'That programs can still use'),
    ...has('swap') ? [memoryRow(report, at, 'swap', 'Swap', 'Disk space used as memory')] : [],
    ...has('shm') ? [memoryRow(report, at, 'shm', 'Files in memory', '/dev/shm')] : [],
  ]
}

const seconds = (ms: number) => `${(ms / 1000).toLocaleString(undefined, { maximumFractionDigits: ms < 100 ? 2 : 1 })} s`
const percent = (value: number) => `${value.toLocaleString(undefined, { maximumFractionDigits: 1 })}%`

/** A point of these kinds is a whole half hour (#3687): the highest minute, or the sum of the counts. */
function timeRow(report: HostReport, at: At, field: string, name: string, what: string, note: string): Row {
  const series = seriesOf(report, 'response')
  const last = series.at(-1)
  const value = numbers(last?.values)?.[field]
  return {
    name, what, column: 'Highest',
    value: !last ? 'Not recorded yet' : value == null ? 'No requests' : seconds(value),
    note: last ? note : '',
    chip: !last ? UNKNOWN : aged(last.observed_at, at) ?? { tone: 'recorded', text: 'Recorded' },
    chart: chartOf(name, lineOf(series, values => values[field]), 1000, seconds),
  }
}

/** The Mail server reports the counts with its calls, so a time without calls has no point. */
function callRow(report: HostReport, { old, now }: At): Row {
  const name = 'Agent calls that timed out'
  const series = seriesOf(report, 'mail_call_counts')
  const half = (time: number) => Math.floor(time / 1800_000)
  const ahead = now !== null && series.some(reading => when(reading.observed_at) - now > AHEAD_MS)
  const recent = now === null ? [] : series.filter(reading => half(when(reading.observed_at)) >= half(now) - 1)
  const sum = (field: string) => recent.reduce((total, reading) => total + (numbers(reading.values)?.[field] ?? 0), 0)
  const calls = sum('calls'), timeouts = sum('timeouts')
  return {
    name, what: 'Of the calls of the agents to the Mail server', column: 'Timed out',
    value: !series.length ? 'Not recorded yet' : now === null || ahead ? 'Not known' : calls ? percent(timeouts / calls * 100) : 'No calls reported',
    note: calls && !ahead ? `${amount(timeouts)} of ${amount(calls)} in the last two half hours` : '',
    chip: old && series.length ? OUT_OF_DATE : calls && !ahead ? { tone: 'recorded', text: 'Recorded' } : UNKNOWN,
    chart: chartOf(name, lineOf(series, values => values.calls ? values.timeouts! / values.calls * 100 : null), 1, percent),
  }
}

export const responseRows = (report: HostReport, at: At): Row[] => [
  timeRow(report, at, 'max_minute_p95_ms', 'Answer time', '95 of 100 requests are faster', 'Highest minute of the last half hour'),
  timeRow(report, at, 'loop_delay_max_ms', 'Delay inside the controller', 'How long work waits for its turn', 'Longest of the last half hour'),
  callRow(report, at),
]

const CAUSES: Record<string, string> = {
  computer: 'the computer restarted', sleep: 'the clock jumped, or the computer slept', controller: 'the factory did not run',
}
const DAYS_30 = 30 * 24 * 3600_000

function duration(ms: number) {
  const minutes = Math.round(ms / 60_000)
  return [minutes >= 60 && `${Math.floor(minutes / 60)} h`, minutes % 60 > 0 && `${minutes % 60} min`].filter(Boolean).join(' ')
}

/** The recorded gaps of 30 days, from 5 minutes. Null: the report does not say. */
export function timeAway(report: HostReport, now: number) {
  return report.gaps?.map(gap => ({ ...gap, from: when(gap.started_at), to: when(gap.ended_at) }))
    .filter(gap => gap.to >= now - DAYS_30 && gap.to - gap.from >= 300_000)
    .map(gap => ({ id: gap.id, length: duration(gap.to - gap.from), span: `${moment(gap.from)} to ${new Date(gap.from).toDateString() === new Date(gap.to).toDateString() ? clockTime(gap.to) : moment(gap.to)}`, cause: CAUSES[gap.kind] ?? 'cause not known' })) ?? null
}

/** The newest restart of the computer, and its teams that the server says still need a start. */
export function waitingTeams(report: HostReport) {
  const restart = report.gaps?.find(gap => gap.kind === 'computer')
  const rows = (report.gap_teams ?? []).filter(row => restart && row.gap_id === restart.id && row.needs_start === true)
  return restart && rows.length ? { restart, rows } : null
}

/** A hold or a problem keeps the first place. Without one, a team that waits is a warning, never "healthy". */
export function withOutage(state: HostState, report: HostReport, names: Map<number, string>): HostState {
  const waiting = waitingTeams(report)
  const hidden = (report.left_out?.waiting_teams ?? 0) > 0
    ? ['The report does not show all teams that wait after the restart.'] : []
  if (!waiting) {
    if (!hidden.length) return state
    return state.tone === 'ok' ? { tone: 'unknown', title: 'The page does not show all teams after the restart', lines: hidden }
      : { ...state, lines: [...state.lines, ...hidden] }
  }
  const teams = waiting.rows.map(row => ({ id: row.preset_id, name: names.get(row.preset_id) ?? `${row.preset_id}` }))
  const one = teams.length === 1
  const notStarted = `The team${one ? '' : 's'} ${teams.map(team => team.name).join(', ')} ${one ? 'is' : 'are'} not started yet.`
  if (state.tone !== 'ok') return { ...state, lines: [...state.lines, notStarted, ...hidden], teams }
  const from = when(waiting.restart.started_at), to = when(waiting.restart.ended_at)
  return {
    tone: 'warning', title: `The factory was away for ${age(to - from)}`, teams,
    lines: [`From ${moment(from)} to ${moment(to)}. The computer restarted.`, notStarted, ...hidden,
      `Until 15 minutes after ${one ? 'its' : 'their'} start, no issue of ${one ? 'this team' : 'these teams'} is stopped for waiting too long.`,
      ...waiting.rows.some(row => row.reminder === null)
        ? ['After 24 hours without a start, the factory tells the Supervisor of the team, if it has one. The issues still wait.'] : []],
  }
}

/** The factory sends a sign every 5 minutes (#3460). After twice that, the last one is late. */
export function signOfLife(report: HostReport, { old, now }: At): { chip: Chip; text: string; setUp: boolean } {
  const sign = report.sign_of_life
  const every = 'Every 5 minutes to the address that you set. That service tells you when the sign stops.'
  if (!sign) return { chip: { tone: 'unknown', text: 'Not known' }, text: 'This factory does not say.', setUp: true }
  const sent = sign.sent_at === null ? null : when(sign.sent_at)
  // An old page knows nothing of now, also not that no address is set.
  if (old) {
    return { chip: OUT_OF_DATE, setUp: true,
      text: !sign.set ? 'At the last read, no address was set.'
        : sent === null ? 'At the last read, no sign had got through.' : `At the last read, the last sign got through at ${clockTime(sent)}.` }
  }
  if (!sign.set) {
    return { chip: { tone: 'unknown', text: 'Not set up' }, setUp: false,
      text: 'A computer that is gone cannot report itself. A free monitoring service can tell you when the sign of life stops.' }
  }
  if (sent === null) {
    return { chip: { tone: 'unknown', text: 'Not sent yet' }, setUp: true,
      text: 'No sign has got through since the factory started, or since the address changed.' }
  }
  if (now === null) return { chip: UNKNOWN, text: every, setUp: true }
  if (sent - now > AHEAD_MS) {
    return { chip: { tone: 'unknown', text: 'Not known' }, setUp: true, text: 'The time of the last sign is ahead of the server clock.' }
  }
  return { setUp: true, text: every, chip: now - sent > 600_000
    ? { tone: 'warning', text: `Not sent for ${age(now - sent)}` } : { tone: 'ok', text: `Sent ${age(now - sent)} ago` } }
}
