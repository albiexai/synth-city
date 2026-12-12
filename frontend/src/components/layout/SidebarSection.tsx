import { useEffect, useRef, useState, type PointerEvent, type ReactNode } from 'react'
import { Link, NavLink, useLocation } from 'react-router-dom'
import { ChevronRight } from 'lucide-react'
import { cn } from '@/lib/utils'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { useOptionalProviderContext } from '@/contexts/ProviderContext'
import { useProviderOperations } from '@/hooks/useProviders'
import { fetchAgentTeamPresets } from '@/features/agent-teams/api'
import { nameOf } from '@/features/factory/RetrospectivesList'
import { apiClient } from '@/lib/api'
import type { CampaignListResponse, CampaignRow } from '@/types/factory'
import { harnesses } from '@/features/factory/filterHelpers'
import { availablePages } from '@/features/harnesses/harnessPages'
import { surfaceInfo, surfaceName } from '@/features/harnesses/surfaceCatalog'
import type { AgentProviderId } from '@/types/providers'
import { rememberName } from './recentPages'
import { activeHref, fixedChildren, linkClass, teamRows, type NavChild, type NavEntry, type NavRow as Row, type NavSource, type NavViewer } from './navTable'

const focus = 'focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-current focus-visible:ring-inset'
const childClass = (active: boolean) => cn('flex min-h-9 min-w-0 flex-1 items-center gap-2 rounded px-2 py-1 text-sm transition-colors', focus, active ? 'bg-accent font-semibold text-foreground' : 'text-muted-foreground hover:bg-accent hover:text-accent-foreground')
const chevronClass = cn('flex shrink-0 items-center justify-center rounded text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground', focus)


/** The teams, read once per mount when the section first opens. Loading or an error leaves only the fixed links. */
function useTeamRows(wanted: boolean): Row[] {
  const [rows, setRows] = useState<Row[]>([])
  const started = useRef(false)
  useEffect(() => {
    if (!wanted || started.current) return
    started.current = true
    fetchAgentTeamPresets().then(({ presets }) => setRows(remembered(teamRows(presets)))).catch(() => setRows([]))
  }, [wanted])
  return rows
}

/** The live campaigns, marked, then the last finished ones: two reads once per mount when the section first opens
 * (Supervisor clarification on #2169: direct reads, so no refresh after the user's writes). An error in either read
 * leaves only the fixed links. */
function useInsightRows(wanted: boolean): Row[] {
  const [rows, setRows] = useState<Row[]>([])
  const started = useRef(false)
  useEffect(() => {
    if (!wanted || started.current) return
    started.current = true
    const read = (status: 'live' | 'finished') => apiClient<CampaignListResponse>(`factory/campaigns?status=${status}&limit=${CAMPAIGN_LIMIT}`)
    Promise.all([read('live'), read('finished')]).then(([live, finished]) => setRows(remembered([
      ...live.campaigns.slice(0, CAMPAIGN_LIMIT).map((row) => campaignRow(row, true)),
      ...finished.campaigns.slice(0, CAMPAIGN_LIMIT).map((row) => campaignRow(row, false)),
    ]))).catch(() => setRows([]))
  }, [wanted])
  return rows
}

const CAMPAIGN_LIMIT = 3

/** Loaded team and campaign names label the Recent list; they stay in memory. */
const remembered = (rows: Row[]) => { rows.forEach((row) => rememberName(row.href, row.label)); return rows }
const campaignRow = (row: CampaignRow, live: boolean): Row => ({
  label: `${nameOf(row.selector).name}${row.team ? ` · ${row.team.name}` : ''}`, href: `/insights/retrospectives/${row.id}`, live,
})

/** The harnesses of the registry. While the registry read fails, none: an older list can name a harness that is gone. */
function useHarnessRows(): Row[] {
  const context = useOptionalProviderContext()
  const providers = context?.error ? [] : context?.providers ?? []
  return providers.map((provider) => ({ label: harnesses[provider.id] ?? provider.display_name, href: `/harnesses/${provider.id}`, harness: provider.id }))
}

function useSourceRows(source: NavSource | null, wanted: boolean): Row[] {
  const teams = useTeamRows(source === 'teams' && wanted)
  const insights = useInsightRows(source === 'insights' && wanted)
  const providers = useHarnessRows()
  if (source === 'teams') return teams
  if (source === 'insights') return insights
  if (source === 'harnesses') return providers
  return []
}

export type OpenState = { isOpen: (key: string) => boolean; toggle: (key: string) => void; isManual: (key: string) => boolean; toggleManual: (key: string) => void }

/** A section of the nav: today's link, a chevron, and its children inline, or in a menu when the sidebar shows icons only. */
export function SidebarSection({ entry, collapsed, iconOnly, nav, viewer }: { entry: NavEntry; collapsed: boolean; iconOnly: boolean; nav: OpenState; viewer: NavViewer }) {
  const { pathname, search } = useLocation()
  const params = new URLSearchParams(search)
  const open = nav.isOpen(entry.href)
  const [menuOpen, setMenuOpen] = useState(false)
  const [wanted, setWanted] = useState(false)
  // The section's children load from the first time it opens, and stay loaded for this mount.
  if ((open || menuOpen) && !wanted) setWanted(true)
  const source = typeof entry.children === 'string' ? entry.children : null
  const rows = useSourceRows(source, wanted)
  const links: Row[] = [...rows, ...fixedChildren(entry).filter((child) => child.visible?.(viewer) ?? true)]
  const current = activeHref(links, pathname, params)
  const id = `nav-section-${entry.href.slice(1)}`
  const Icon = entry.icon
  const sectionLink = <NavLink title={entry.label} aria-label={entry.label} to={entry.href} end={entry.end} className={linkClass}><Icon className="h-4 w-4 shrink-0" />{!collapsed && <span className="hidden md:inline">{entry.label}</span>}</NavLink>

  if (iconOnly) return <SectionMenu entry={entry} links={links} current={current} open={menuOpen} setOpen={setMenuOpen}>{sectionLink}</SectionMenu>
  return <div>
    <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-1">
      {sectionLink}
      <button type="button" className={cn(chevronClass, 'h-11 w-8')} aria-label={`${open ? 'Collapse' : 'Expand'} ${entry.label}`} aria-expanded={open} aria-controls={id} onClick={() => nav.toggle(entry.href)}>
        <ChevronRight className={cn('h-4 w-4 transition-transform', open && 'rotate-90')} aria-hidden="true" />
      </button>
    </div>
    <ul id={id} hidden={!open} className="mt-1 space-y-0.5 pl-6">
      {open && links.map((link) => <li key={link.href}>
        {link.harness
          ? <HarnessRow row={link as Row & { harness: AgentProviderId }} active={current === link.href} nav={nav} />
          : <ChildLink row={link} active={current === link.href} />}
      </li>)}
    </ul>
  </div>
}

function ChildLink({ row, active, onSelect }: { row: Row; active: boolean; onSelect?: () => void }) {
  return <Link to={row.href} aria-current={active ? 'page' : undefined} className={childClass(active)} onClick={onSelect}>
    <span className="min-w-0 flex-1 truncate">{row.label}</span>
    {row.live && <span className="shrink-0 rounded border border-primary px-1 text-xs text-primary">live</span>}
    {row.count !== undefined && <span className="shrink-0 text-xs text-muted-foreground">{row.count}</span>}
  </Link>
}

/** The page of a harness that the route names, from the route alone: ``/harnesses/:id/:surface`` and deeper. A surface
 * the catalog of surfaces does not know gives none, and so does the harness page itself. */
function routeLeaf(id: AgentProviderId, pathname: string): NavChild | null {
  const prefix = `/harnesses/${id}/`
  if (!pathname.startsWith(prefix)) return null
  const surface = pathname.slice(prefix.length).split('/')[0]
  if (!Object.hasOwn(surfaceInfo, surface)) return null
  const label = surfaceName(id, surface)
  return label ? { label, href: `${prefix}${surface}` } : null
}

/** A harness, with its own pages as a third level. The route alone shows only its active page, without a catalog
 * read. When the viewer expands the harness, its catalog is read and every available page shows; until the catalog
 * arrives, only the active page. */
function HarnessRow({ row, active, nav }: { row: Row & { harness: AgentProviderId }; active: boolean; nav: OpenState }) {
  const { pathname } = useLocation()
  const expanded = nav.isManual(row.href)
  const leaf = routeLeaf(row.harness, pathname)
  const id = `nav-harness-${row.harness}`
  return <>
    <div className="flex items-center gap-1">
      <ChildLink row={row} active={active} />
      <button type="button" className={cn(chevronClass, 'h-9 w-7')} aria-label={`${expanded ? 'Collapse' : 'Expand'} ${row.label}`} aria-expanded={expanded} aria-controls={id} onClick={() => nav.toggleManual(row.href)}>
        <ChevronRight className={cn('h-3.5 w-3.5 transition-transform', expanded && 'rotate-90')} aria-hidden="true" />
      </button>
    </div>
    <ul id={id} hidden={!expanded && !leaf} className="space-y-0.5 pl-4">
      {expanded ? <HarnessPages id={row.harness} leaf={leaf} /> : leaf && <li><ChildLink row={leaf} active /></li>}
    </ul>
  </>
}

function HarnessPages({ id, leaf }: { id: AgentProviderId; leaf: NavChild | null }) {
  const { pathname, search } = useLocation()
  const metadata = useOptionalProviderContext()?.providers.find((provider) => provider.id === id)
  const { catalog } = useProviderOperations(id)
  const pages: NavChild[] = catalog
    ? availablePages(id, metadata, catalog).map((page) => ({ label: surfaceName(id, page.surface) ?? page.info.name, href: `/harnesses/${id}/${page.surface}` }))
    : leaf ? [leaf] : []
  const current = activeHref(pages, pathname, new URLSearchParams(search))
  return <>{pages.map((page) => <li key={page.href}><ChildLink row={page} active={current === page.href} /></li>)}</>
}

const HOVER_CLOSE_MS = 150

/** The menu of a section in the icon-only sidebar. It opens on click, Enter or Space on its chevron, or on hover with
 * a mouse; never on focus alone. It lists the section's own link first, then its children. */
function SectionMenu({ entry, links, current, open, setOpen, children }: { entry: NavEntry; links: Row[]; current: string | null; open: boolean; setOpen: (open: boolean) => void; children: ReactNode }) {
  const { pathname, search } = useLocation()
  const byHover = useRef(false)
  const escaped = useRef(false)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const cancel = () => { if (timer.current) clearTimeout(timer.current); timer.current = null }
  const hoverOpen = (event: PointerEvent) => {
    if (event.pointerType !== 'mouse') return
    cancel()
    if (!open) { byHover.current = true; setOpen(true) }
  }
  const hoverLeave = (event: PointerEvent) => {
    if (event.pointerType !== 'mouse' || !byHover.current) return
    cancel()
    timer.current = setTimeout(() => setOpen(false), HOVER_CLOSE_MS)
  }
  useEffect(() => cancel, [])
  // Navigation closes the menu.
  useEffect(() => { setOpen(false) }, [pathname, search, setOpen])
  // A click on a menu that hover opened keeps it open, instead of closing it.
  const keep = () => { byHover.current = false; cancel() }
  const change = (next: boolean) => { if (next) byHover.current = false; cancel(); setOpen(next) }
  return <div className="relative">
    {children}
    <Popover open={open} onOpenChange={change}>
      <PopoverTrigger asChild>
        <button type="button" className={cn(chevronClass, 'absolute right-0 top-1/2 h-6 w-4 -translate-y-1/2')} aria-label={`${entry.label} menu`} onPointerEnter={hoverOpen} onPointerLeave={hoverLeave}
          onClick={(event) => { if (open && byHover.current) { event.preventDefault(); keep() } }}>
          <ChevronRight className="h-3 w-3" aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent side="right" align="start" aria-label={`${entry.label} menu`} onPointerEnter={hoverOpen} onPointerLeave={hoverLeave}
        onOpenAutoFocus={(event) => { if (byHover.current) event.preventDefault() }}
        onEscapeKeyDown={() => { escaped.current = true }}
        onCloseAutoFocus={(event) => {
          // Escape returns focus to the chevron however the menu opened. A pointer leaving a menu that hover opened
          // moves no focus.
          if (byHover.current && !escaped.current) event.preventDefault()
          escaped.current = false
        }}>
        <ul className="space-y-0.5">
          <li><ChildLink row={{ label: entry.label, href: entry.href }} active={false} onSelect={() => setOpen(false)} /></li>
          {links.map((link) => <li key={link.href}><ChildLink row={link} active={current === link.href} onSelect={() => setOpen(false)} /></li>)}
        </ul>
      </PopoverContent>
    </Popover>
  </div>
}
