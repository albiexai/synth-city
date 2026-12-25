import { useCallback, useEffect, useState } from 'react'
import { Link, NavLink, useLocation } from 'react-router-dom'
import { PanelLeftClose, PanelLeftOpen, Search } from 'lucide-react'
import { cn } from '@/lib/utils'
import { useSidebar } from '@/contexts/SidebarContext'
import { usePermissions } from '@/features/auth/usePermissions'
import { linkClass, navTable, readNavOpen, writeNavOpen, type NavViewer } from './navTable'
import { SidebarSection, type OpenState } from './SidebarSection'
import { recentLabel, recentPathOf, recentPaths, subscribeRecent, subscribeReplaced } from './recentPages'
import { isMacPlatform, openSwitcher } from './quickSwitcherSearch'

const inside = (key: string, pathname: string) => pathname === key || pathname.startsWith(`${key}/`)

/** ``MainLayout`` shows icons only below 768 px. */
function useWide() {
  const [wide, setWide] = useState(() => window.innerWidth >= 768)
  useEffect(() => {
    const update = () => setWide(window.innerWidth >= 768)
    window.addEventListener('resize', update)
    return () => window.removeEventListener('resize', update)
  }, [])
  return wide
}

/** A section is open when the user opened it (kept in storage), or while the route is inside it (not kept). A manual
 * close holds until the route leaves the section. */
function useOpenState(): OpenState {
  const { pathname } = useLocation()
  const [stored, setStored] = useState<string[]>(readNavOpen)
  const [closedHere, setClosedHere] = useState<string[]>([])
  const [route, setRoute] = useState(pathname)
  // #3004: the stored sections can change under the sidebar. Old state must not be written back.
  useEffect(() => subscribeReplaced(() => setStored(readNavOpen())), [])
  if (route !== pathname) {
    setRoute(pathname)
    setClosedHere((keys) => keys.filter((key) => inside(key, pathname)))
  }
  const isOpen = useCallback((key: string) => stored.includes(key) || (inside(key, pathname) && !closedHere.includes(key)), [stored, closedHere, pathname])
  const toggle = useCallback((key: string) => {
    const next = isOpen(key) ? stored.filter((item) => item !== key) : [...stored, key]
    if (isOpen(key)) { if (inside(key, pathname)) setClosedHere((keys) => [...keys, key]) }
    else setClosedHere((keys) => keys.filter((item) => item !== key))
    setStored(next)
    writeNavOpen(next)
  }, [isOpen, stored, pathname])
  // A harness's full page list shows only when the viewer expanded it; the route alone shows only its active page.
  const isManual = useCallback((key: string) => stored.includes(key), [stored])
  const toggleManual = useCallback((key: string) => {
    const next = stored.includes(key) ? stored.filter((item) => item !== key) : [...stored, key]
    setStored(next)
    writeNavOpen(next)
  }, [stored])
  return { isOpen, toggle, isManual, toggleManual }
}

/** The last pages the viewer opened, without the current one, labelled from the nav at render. */
function RecentPages({ viewer }: { viewer: NavViewer }) {
  const { pathname, search } = useLocation()
  const [paths, setPaths] = useState(recentPaths)
  useEffect(() => subscribeRecent(() => setPaths(recentPaths())), [])
  const current = recentPathOf(pathname, search) ?? pathname
  const items = paths.filter((path) => path !== current)
    .map((path) => ({ path, label: recentLabel(path, viewer) }))
    .filter((item): item is { path: string; label: string } => item.label !== null)
  if (!items.length) return null
  return <nav aria-label="Recent" className="border-t p-2">
    <h2 className="px-2 pb-1 text-xs font-semibold uppercase tracking-wide text-muted-foreground">Recent</h2>
    <ul className="space-y-0.5">{items.map(({ path, label }) => <li key={path}>
      <Link to={path} title={label} className="flex min-h-9 items-center rounded px-2 py-1 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-current focus-visible:ring-inset">
        <span className="min-w-0 truncate">{label}</span>
      </Link>
    </li>)}</ul>
  </nav>
}

export function Sidebar() {
  const { collapsed, setCollapsed } = useSidebar()
  const { role } = usePermissions()
  const viewer: NavViewer = { role }
  const wide = useWide()
  const nav = useOpenState()
  const [shortcut] = useState(() => isMacPlatform() ? '⌘K' : 'Ctrl K')
  return <aside className={cn('flex shrink-0 flex-col border-r bg-background w-14 md:relative', collapsed ? 'md:w-14' : 'md:w-60')}>
    <div className="px-2 pt-2">{collapsed || !wide
      ? <button type="button" aria-label="Go to…" title="Go to…" onClick={openSwitcher} className="flex min-h-11 w-full items-center justify-center rounded p-2 text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-current focus-visible:ring-inset"><Search className="h-4 w-4" /></button>
      : <button type="button" onClick={openSwitcher} className="flex min-h-9 w-full items-center gap-2 rounded-md border bg-background px-2 text-sm text-muted-foreground transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-current focus-visible:ring-inset">
        <Search className="h-4 w-4 shrink-0" /><span className="flex-1 text-left">Go to…</span><kbd className="rounded border px-1 font-sans text-xs">{shortcut}</kbd>
      </button>}</div>
    <nav aria-label="Main navigation" className="flex-1 space-y-1 overflow-y-auto p-2">{navTable.filter((entry) => !entry.switcherOnly && (entry.visible?.(viewer) ?? true)).map((entry) => entry.children
      ? <SidebarSection key={entry.href} entry={entry} collapsed={collapsed} iconOnly={collapsed || !wide} nav={nav} viewer={viewer} />
      : <NavLink key={entry.href} title={entry.label} aria-label={entry.label} to={entry.href} end={entry.end} className={linkClass}><entry.icon className="h-4 w-4 shrink-0" />{!collapsed && <span className="hidden md:inline">{entry.label}</span>}</NavLink>)}</nav>
    {!collapsed && wide && <RecentPages viewer={viewer} />}
    <button className="hidden min-h-11 md:flex justify-center border-t p-3 transition-colors hover:bg-accent hover:text-accent-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-current focus-visible:ring-inset" aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'} onClick={() => setCollapsed(!collapsed)}>{collapsed ? <PanelLeftOpen className="h-4 w-4" /> : <PanelLeftClose className="h-4 w-4" />}</button>
  </aside>
}
