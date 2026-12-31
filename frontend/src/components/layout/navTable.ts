import { LayoutDashboard, ClipboardList, FolderGit2, Users, UsersRound, MonitorPlay, Bot, Settings, Mail, ScrollText, ShieldCheck, Server, type LucideIcon } from 'lucide-react'
import { PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'
import { cn } from '@/lib/utils'
import type { AgentTeamPreset } from '@/types/agentTeams'
import type { AgentProviderId } from '@/types/providers'

/** Who is looking at the nav. ``null`` is an unknown role. */
export type NavViewer = { role: 'admin' | 'member' | null }
/** Absent means shown. A predicate decides what ``null`` means for its own entry. */
export type NavVisible = (viewer: NavViewer) => boolean
/** ``match`` refines the active state of a link that differs from a sibling only in its query. */
export type NavChild = { label: string; href: string; visible?: NavVisible; match?: (search: URLSearchParams) => boolean }
export type NavSource = 'teams' | 'insights' | 'harnesses'
/** A loaded child: a team with its enabled slots, a campaign that may be live, or a harness. */
export type NavRow = NavChild & { count?: number; live?: boolean; harness?: AgentProviderId }
export type NavEntry = {
  label: string
  href: string
  icon: LucideIcon
  end?: boolean
  children?: NavChild[] | NavSource
  visible?: NavVisible
  /** A page reached only from the quick switcher (N3), never shown in the sidebar. */
  switcherOnly?: boolean
}

const mailTab = (search: URLSearchParams) => search.get('tab') === 'conversations' ? 'conversations' : 'team'

export const navTable: NavEntry[] = [
  { label: 'Overview', href: '/', icon: LayoutDashboard, end: true },
  { label: 'Work', href: '/work', icon: ClipboardList },
  { label: 'Repositories', href: '/repositories', icon: FolderGit2 },
  { label: 'Teams', href: '/teams', icon: UsersRound, children: 'teams' },
  { label: 'Live sessions', href: '/agent-bridge', icon: MonitorPlay },
  // S6b: a Supervisor belongs to a signed-in user, so with no role the page is not in the navigation.
  { label: 'Supervisor', href: '/supervisor', icon: Bot, visible: (viewer) => viewer.role !== null },
  { label: 'Harnesses', href: '/harnesses', icon: Settings, children: 'harnesses' },
  { label: 'Agent Mail', href: '/agent-mail', icon: Mail, children: [
    { label: 'Team', href: '/agent-mail?tab=team', match: (search: URLSearchParams) => mailTab(search) === 'team' },
    { label: 'Conversations', href: '/agent-mail?tab=conversations', match: (search: URLSearchParams) => mailTab(search) === 'conversations' },
    { label: 'External actors', href: '/agent-mail/external-actors' },
  ] },
  { label: 'Insights', href: '/insights', icon: ScrollText, children: 'insights' },
  // H8: admins only. While the role is unknown, it shows like other pages.
  { label: 'Installation', href: '/installation', icon: ShieldCheck, visible: (viewer) => viewer.role !== 'member' },
  { label: 'Host', href: '/host', icon: Server, visible: (viewer) => viewer.role === 'admin' },
  { label: 'Users', href: '/users', icon: Users, visible: (viewer) => viewer.role === 'admin' },
  { label: 'Add repository', href: '/repositories/new', icon: FolderGit2, switcherOnly: true },
  { label: 'Host limits', href: '/host/settings', icon: Settings, switcherOnly: true, visible: (viewer) => viewer.role === 'admin' },
]

/** The fixed links of a dynamic section. They show after its loaded children, and alone while loading or on an error. */
export const sourceLinks: Record<NavSource, NavChild[]> = {
  teams: [{ label: 'All teams', href: '/teams' }],
  insights: [{ label: 'All retrospectives', href: '/insights/retrospectives' }, { label: 'Audit log', href: '/insights/audit' }],
  harnesses: [{ label: 'Folders', href: '/harnesses/folders' }],
}

/** Routes the quick switcher (N3) does not offer, each with its reason. Every other route is a switcher entry or one of
 * its dynamic groups (harness pages, teams, campaigns, work items). */
export const SWITCHER_EXCLUDED_ROUTES: { route: string; reason: string }[] = [
  ...['/audit', '/agent-teams', '/projects', '/insights', '/harnesses/:providerId/summary']
    .map((route) => ({ route, reason: 'A redirect alias: the switcher offers its target.' })),
  { route: '/cc-bridge', reason: 'The old path of Live sessions (/agent-bridge), which the switcher offers.' },
  ...['/agents', '/backup', '/commands', '/config', '/context', '/hooks', '/mcp', '/memory', '/output-styles', '/permissions',
    '/plans', '/plugins', '/sessions', '/skills', '/statusline', '/usage', '/plans/:filename', '/sessions/:projectFolder/:sessionId']
    .map((route) => ({ route, reason: 'A legacy settings path that redirects to its harness page.' })),
  { route: '/*', reason: 'The not-found page.' },
  ...['/sign-in', '/auth/callback']
    .map((route) => ({ route, reason: 'A sign-in step reached by redirect, not chosen from the switcher.' })),
  ...['/insights/retrospectives/:campaignId/ci', '/harnesses/:providerId/plans/:filename', '/harnesses/:providerId/sessions/:projectFolder/:sessionId', '/repositories/:scopeId']
    .map((route) => ({ route, reason: 'A detail page reached from its parent page.' })),
]

export const fixedChildren = (entry: NavEntry): NavChild[] =>
  entry.children === undefined ? [] : typeof entry.children === 'string' ? sourceLinks[entry.children] : entry.children

const shown = (item: { visible?: NavVisible }, viewer: NavViewer) => item.visible?.(viewer) ?? true

/** Every fixed page and child the viewer may see, with its label path. */
export function flattenNav(viewer: NavViewer): { label: string; href: string; path: string[] }[] {
  return navTable.filter((entry) => shown(entry, viewer)).flatMap((entry) => [
    { label: entry.label, href: entry.href, path: [entry.label] },
    ...fixedChildren(entry).filter((child) => shown(child, viewer))
      .map((child) => ({ label: child.label, href: child.href, path: [entry.label, child.label] })),
  ])
}

/** How closely a link matches the location: -1 for no match, more for a longer path, most for an exact one. */
export function matchScore(link: NavChild | string, pathname: string, search: URLSearchParams): number {
  const href = typeof link === 'string' ? link : link.href
  const path = href.split('?')[0]
  if (typeof link !== 'string' && link.match && !link.match(search)) return -1
  if (pathname === path) return path.length * 2 + 1
  return path !== '/' && pathname.startsWith(`${path}/`) ? path.length * 2 : -1
}

/** The one link of a list that the location selects: the closest match, so a parent page loses to its child. */
export function activeHref(links: NavChild[], pathname: string, search: URLSearchParams): string | null {
  let best: string | null = null
  let score = -1
  for (const link of links) {
    const next = matchScore(link, pathname, search)
    if (next > score) { score = next; best = link.href }
  }
  return best
}

const NAV_OPEN_KEY = PRODUCT_STORAGE_KEYS.navOpen
// The open sections and the recent pages: sign-out clears both.
const NAV_STORAGE_KEYS: string[] = [NAV_OPEN_KEY, PRODUCT_STORAGE_KEYS.navRecent]

// #3004: the two lists belong to one user id. A person who signs in before the page knows whether sign-in is required
// waits. While another id waits, the lists read as empty and are not written, also after a reload.
const OWNER_KEY = PRODUCT_STORAGE_KEYS.navOwner
const PENDING_KEY = PRODUCT_STORAGE_KEYS.navPending

function readId(key: string): number | null {
  try {
    const stored = Number(window.localStorage.getItem(key) ?? NaN)
    return Number.isInteger(stored) ? stored : null
  } catch { return null }
}

/** The user id that the lists belong to. Null: it is not known. */
export const pageOwner = () => readId(OWNER_KEY)
export const waitingPerson = () => readId(PENDING_KEY)

export function pagesHeld(): boolean {
  const [owner, waiting] = [pageOwner(), waitingPerson()]
  return owner !== null && waiting !== null && owner !== waiting
}

export function holdPages(userId: number): void {
  try { window.localStorage.setItem(PENDING_KEY, String(userId)) } catch { /* Storage can be unavailable. */ }
}

export function releasePages(): void {
  try { window.localStorage.removeItem(PENDING_KEY) } catch { /* Storage can be unavailable. */ }
}

export function setPageOwner(userId: number): void {
  try { window.localStorage.setItem(OWNER_KEY, String(userId)) } catch { return /* Storage can be unavailable. */ }
  releasePages()
}

/** The sections the user opened by hand. A value that is not a list of names is discarded. */
export function readNavOpen(): string[] {
  if (pagesHeld()) return []
  try {
    const raw = window.localStorage.getItem(NAV_OPEN_KEY)
    if (raw === null) return []
    const value: unknown = JSON.parse(raw)
    if (Array.isArray(value) && value.every((key) => typeof key === 'string')) return value
  } catch { /* Storage can be unavailable, or the value is not JSON. */ }
  try { window.localStorage.removeItem(NAV_OPEN_KEY) } catch { /* Storage can be unavailable: start closed. */ }
  return []
}

export function writeNavOpen(keys: string[]): void {
  if (pagesHeld()) return
  try {
    window.localStorage.setItem(NAV_OPEN_KEY, JSON.stringify(keys))
  } catch { /* Storage can be unavailable: the state lasts for this page only. */ }
}

/** Removes the nav's stored state. The sign-in item calls it on sign-out. */
export function clearNavStorage(): void {
  for (const key of NAV_STORAGE_KEYS) {
    try { window.localStorage.removeItem(key) } catch { /* Storage can be unavailable. */ }
  }
}

/** Today's class of a top-level link. */
export const linkClass = ({ isActive }: { isActive: boolean }) => cn('flex min-h-11 items-center gap-2 rounded border-l-4 p-2 text-sm transition-colors focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-current focus-visible:ring-inset', isActive ? 'border-primary bg-accent font-semibold text-foreground' : 'border-transparent text-muted-foreground hover:bg-accent hover:text-accent-foreground')

export const TEAM_LIMIT = 8

/** #2286: a team's label for these teams. Two teams with one name show their ids. The sidebar and the switcher share it. */
export function teamLabel(presets: AgentTeamPreset[]): (preset: AgentTeamPreset) => string {
  const names = new Map<string, number>()
  for (const preset of presets) names.set(preset.name, (names.get(preset.name) ?? 0) + 1)
  return (preset) => names.get(preset.name)! > 1 ? `${preset.name} #${preset.id}` : preset.name
}

/** At most eight teams. Two teams with one name show their ids. */
export function teamRows(presets: AgentTeamPreset[]): NavRow[] {
  const label = teamLabel(presets)
  return presets.slice(0, TEAM_LIMIT).map((preset) => ({
    label: label(preset),
    href: `/teams/${preset.id}`,
    count: preset.slots.filter((slot) => slot.enabled).length,
  }))
}
