import { useState, type PointerEvent } from 'react'
import { Button } from '@/components/ui/button'
import { amount, clockTime, GIB, type Disk, type Point } from './hostReport'

export type Limits = { warning: number; critical: number } | null
const SPAN = 48 * 3600_000
const TABLE_HOURS = [48, 42, 36, 30, 24, 18, 12, 6, 3, 1, 0]
const WARNING_LINE = { strokeDasharray: '9 5' }, CRITICAL_LINE = { strokeDasharray: '2 3' }
const moment = (at: number) => `${new Date(at).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })}, ${clockTime(at)}`

/** The free space of one disk, with its limit lines. A missing or unknown reading breaks the line. */
function Plot({ disk, limits, now, step, big }: { disk: Disk; limits: Limits; now: number; step: number; big?: boolean }) {
  const [hover, setHover] = useState<Point | null>(null)
  const top = Math.max(...disk.series.map(point => point.free ?? 0), limits?.warning ?? 0) * 1.1 || 1
  const x = (at: number) => Math.max(0, (at - now + SPAN) / SPAN * 1000)
  const y = (free: number) => 100 - free / top * 100
  let path = '', last = -Infinity
  for (const point of disk.series) {
    if (point.free === null) { last = -Infinity; continue }
    path += `${point.at - last > step * 2.5 ? 'M' : 'L'}${x(point.at).toFixed(1)} ${y(point.free).toFixed(1)}`
    last = point.at
  }
  function move(event: PointerEvent<SVGSVGElement>) {
    const box = event.currentTarget.getBoundingClientRect()
    const at = now - SPAN + (event.clientX - box.left) / box.width * SPAN
    setHover(disk.series.reduce<Point | null>((best, point) => !best || Math.abs(point.at - at) < Math.abs(best.at - at) ? point : best, null))
  }
  // Round values for the scale of the large chart, at most five.
  const every = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000].find(value => top / GIB / value <= 4) ?? 10_000
  const ticks = big ? Array.from({ length: Math.floor(top / GIB / every) + 1 }, (_, index) => index * every) : []
  const line = (value: number, style: typeof WARNING_LINE, colour: string) => <line x1={0} x2={1000} y1={y(value)} y2={y(value)}
    className={colour} strokeWidth={2} style={style} vectorEffect="non-scaling-stroke" />
  return <div className={`relative ${big ? 'ml-10' : ''}`}>
    {ticks.map(tick => <span key={tick} aria-hidden="true" className="absolute right-full mr-2 -translate-y-1/2 text-xs tabular-nums text-muted-foreground"
      style={{ top: `${y(tick * GIB)}%` }}>{amount(tick)}</span>)}
    <svg viewBox="0 0 1000 100" preserveAspectRatio="none" role="img" className={`block w-full overflow-visible ${big ? 'h-44' : 'h-11'}`}
      aria-label={big ? `Free space of ${disk.name}, last 48 hours` : `${disk.name}, free space, last 48 hours`}
      onPointerMove={big ? move : undefined} onPointerLeave={big ? () => setHover(null) : undefined}>
      {big && disk.heldSince !== null && <rect x={x(disk.heldSince)} y={0} width={1000 - x(disk.heldSince)} height={100} className="fill-destructive/10" />}
      {ticks.map(tick => <line key={tick} x1={0} x2={1000} y1={y(tick * GIB)} y2={y(tick * GIB)} className="stroke-border" vectorEffect="non-scaling-stroke" />)}
      {limits && line(limits.warning, WARNING_LINE, 'stroke-warning')}
      {limits && line(limits.critical, CRITICAL_LINE, 'stroke-destructive')}
      <path d={path} fill="none" className="stroke-info" strokeWidth={2} strokeLinejoin="round" vectorEffect="non-scaling-stroke" />
      {hover && <line x1={x(hover.at)} x2={x(hover.at)} y1={0} y2={100} className="stroke-foreground" vectorEffect="non-scaling-stroke" />}
    </svg>
    {hover && <p className="pointer-events-none absolute top-0 whitespace-nowrap rounded-md bg-foreground px-2 py-1 text-xs text-background"
      style={{ left: `${Math.min(80, Math.max(20, x(hover.at) / 10))}%`, transform: 'translateX(-50%)' }}>
      {moment(hover.at)} · <b>{hover.free === null ? 'no reading' : `${amount(hover.free / GIB)} GiB free`}</b>
    </p>}
  </div>
}

export function Spark(props: { disk: Disk; limits: Limits; now: number; step: number }) {
  if (!props.disk.series.some(point => point.free !== null)) return <p className="text-xs text-muted-foreground">No readings</p>
  return <Plot {...props} />
}

export function DiskHistory({ disk, limits, now, step, binned }: { disk: Disk; limits: Limits; now: number; step: number; binned: boolean }) {
  const [table, setTable] = useState(false)
  const at = (hours: number) => {
    const time = now - hours * 3600_000
    const near = disk.series.filter(point => Math.abs(point.at - time) <= step * 1.5)
      .sort((a, b) => Math.abs(a.at - time) - Math.abs(b.at - time))[0]
    return near?.free == null ? 'No reading' : `${amount(near.free / GIB)} GiB`
  }
  const facts = [
    ['Used space, 24 h', disk.day ?? 'Not recorded yet'],
    ['Used space, last hour', disk.lastHour ?? 'Not recorded yet'],
    ['Files that can still be made', disk.space?.free_files == null ? 'Not counted on this disk'
      : new Intl.NumberFormat(undefined, { notation: 'compact', compactDisplay: 'long', maximumFractionDigits: 1 }).format(disk.space.free_files)],
    ['Held new work', disk.heldSince === null ? 'Not now' : `Since ${clockTime(disk.heldSince)}`],
  ]
  return <div className="space-y-3 border-t border-dashed pt-3">
    <h3 className="text-sm font-semibold">Free space, last 48 hours (GiB){binned && ': worst value of each half hour'}</h3>
    <Plot disk={disk} limits={limits} now={now} step={step} big />
    <p className="ml-10 flex justify-between text-xs text-muted-foreground" aria-hidden="true"><span>48 h ago</span><span>24 h ago</span><span>now</span></p>
    {limits && <p className="text-xs text-muted-foreground">Dashed: warning {amount(limits.warning / GIB)} GiB. Dotted: critical {amount(limits.critical / GIB)} GiB.</p>}
    <dl className="flex flex-wrap gap-x-8 gap-y-2">{facts.map(([label, value]) => <div key={label}>
      <dt className="text-xs text-muted-foreground">{label}</dt><dd className="text-sm font-semibold">{value}</dd>
    </div>)}</dl>
    <Button variant="link" className="h-auto min-h-11 p-0 md:min-h-9" aria-expanded={table} onClick={() => setTable(value => !value)}>
      {table ? 'Hide table' : 'Show as table'}
    </Button>
    {table && <table className="w-full text-sm"><caption className="sr-only">Free space of {disk.name}</caption>
      <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">Time</th><th className="py-1">Free</th></tr></thead>
      <tbody>{TABLE_HOURS.map(hours => <tr key={hours} className="border-t"><td className="py-1">{moment(now - hours * 3600_000)}</td><td className="py-1 tabular-nums">{at(hours)}</td></tr>)}</tbody>
    </table>}
  </div>
}
