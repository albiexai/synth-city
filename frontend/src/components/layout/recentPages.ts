import { PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'
import { harnesses } from '@/features/factory/filterHelpers'
import { surfaceInfo, surfaceName } from '@/features/harnesses/surfaceCatalog'
import { fixedChildren, navTable, type NavChild, type NavViewer } from './navTable'

const KEY = PRODUCT_STORAGE_KEYS.navRecent
const OWNER_KEY = PRODUCT_STORAGE_KEYS.navOwner
export const RECENT_LIMIT = 3

/** A path of this app on this origin: it starts with a slash, has no control character, and resolves to this origin
 * (which rejects `//host` and `/\host`, since a URL reads a backslash as a slash). */
export function isLocalPath(value: unknown): value is string {
  if (typeof value !== 'string' || !value.startsWith('/')) return false
  // eslint-disable-next-line no-control-regex
  if (/[\u0000-\u001f\u007f]/.test(value)) return false
  try {
    return new URL(value, window.location.origin).origin === window.location.origin
  } catch {
    return false
  }
}

/** The user id that the recent pages and the open sections belong to (#3004). Null: it is not known. */
export function pageOwner(): number | null {
  try {
    const stored = Number(window.localStorage.getItem(OWNER_KEY) ?? NaN)
    return Number.isInteger(stored) ? stored : null
  } catch { return null }
}

export function setPageOwner(userId: number): void {
  try { window.localStorage.setItem(OWNER_KEY, String(userId)) } catch { /* Storage can be unavailable. */ }
}

/** The stored paths, newest first. A value that is not a list of local paths is discarded. */
function read(): string[] {
  try {
    const raw = window.localStorage.getItem(KEY)
    if (raw === null) return []
    const value: unknown = JSON.parse(raw)
    if (Array.isArray(value) && value.every(isLocalPath)) return value.slice(0, RECENT_LIMIT)
  } catch { /* Storage can be unavailable, or the value is not JSON. */ }
  try { window.localStorage.removeItem(KEY) } catch { /* Storage can be unavailable. */ }
  return []
}

function write(paths: string[]): void {
  try {
    window.localStorage.setItem(KEY, JSON.stringify(paths))
  } catch { /* Storage can be unavailable: the list then lasts for this page only. */ }
}

const listeners = new Set<() => void>()
const notify = () => listeners.forEach((listener) => listener())

/** Tells the subscribers that the stored list changed outside this module (sign-out clears it). */
export function recentsCleared(): void { notify() }

export function subscribeRecent(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

/** The recent paths, newest first. Paths only: names are never stored. */
export function recentPaths(): string[] {
  return read()
}

/** A page's identity, used alike to record, to collapse duplicates and to leave out the current page: the pathname
 * without trailing slashes, under a section of the nav (never `/`), and on Agent Mail its tab. Otherwise none. */
export function recentPathOf(rawPathname: string, search: string): string | null {
  const pathname = canonical(rawPathname)
  if (!navTable.some((entry) => entry.href !== '/' && (pathname === entry.href || pathname.startsWith(`${entry.href}/`)))) return null
  const path = pathname === '/agent-mail'
    ? `/agent-mail?tab=${new URLSearchParams(search).get('tab') === 'conversations' ? 'conversations' : 'team'}`
    : pathname
  return isLocalPath(path) ? path : null
}

const pathnameOf = (path: string) => path.split('?')[0]
/** A pathname without trailing slashes, so that `/work` and `/work/` are one page everywhere. */
const canonical = (pathname: string) => pathname.replace(/\/+$/, '') || '/'
const notFound = new Set<string>()

/** The not-found page reports its own path: it is never recorded, and it leaves the list if it was. */
export function markNotFound(rawPathname: string): void {
  const pathname = canonical(rawPathname)
  notFound.add(pathname)
  const paths = read()
  if (paths.some((path) => pathnameOf(path) === pathname)) {
    write(paths.filter((path) => pathnameOf(path) !== pathname))
    notify()
  }
}

/** Record a page the viewer opened. The write waits until the effects of this render have run, so that the not-found
 * page, which marks its path in the same render, is never recorded and never pushes a valid page out of the list.
 * ``stillHere`` says whether the page is still the one shown: a route that redirected at once (``/insights``) is not. */
export function recordPath(pathname: string, search: string, stillHere?: () => boolean): void {
  const path = recentPathOf(pathname, search)
  if (!path) return
  queueMicrotask(() => {
    if (notFound.has(pathnameOf(path)) || (stillHere && !stillHere())) return
    const paths = read()
    if (paths[0] === path) return
    write([path, ...paths.filter((item) => item !== path)].slice(0, RECENT_LIMIT))
    notify()
  })
}

// Names the sidebar has loaded (teams, campaigns), by path. In memory only: never stored.
const names = new Map<string, string>()

export function rememberName(path: string, name: string): void {
  if (names.get(path) === name) return
  names.set(path, name)
  notify()
}

/** The label of a recent path for this viewer, or null when the viewer cannot see its entry. */
export function recentLabel(path: string, viewer: NavViewer): string | null {
  const pathname = pathnameOf(path)
  // The most specific entry for the page, with its parents. Each one's visibility applies: a hidden child of a visible
  // section hides the page, rather than falling back to the section's name.
  let best: { href: string; chain: NavChild[] } | null = null
  for (const entry of navTable) {
    for (const [item, chain] of [[entry, [entry]] as const, ...fixedChildren(entry).map((child) => [child, [entry, child]] as const)]) {
      const matches = item.href === path || (!item.href.includes('?') && item.href !== '/'
        && (pathname === item.href || pathname.startsWith(`${item.href}/`)))
      if (matches && (!best || item.href.length > best.href.length)) best = { href: item.href, chain: [...chain] }
    }
  }
  if (!best || best.chain.some((item) => item.visible?.(viewer) === false)) return null
  const [, section, id, rest] = pathname.split('/')
  if (section === 'teams' && id) return names.get(`/teams/${id}`) ?? `Team #${id}`
  if (section === 'insights' && id === 'retrospectives' && rest) return names.get(`/insights/retrospectives/${rest}`) ?? `Campaign #${rest}`
  if (section === 'work' && id) return `Work item #${id}`
  if (section === 'harnesses' && id && Object.hasOwn(harnesses, id)) {
    const harness = harnesses[id as keyof typeof harnesses]
    const page = rest && Object.hasOwn(surfaceInfo, rest) ? surfaceName(id, rest) : undefined
    return ['Harnesses', harness, ...(page ? [page] : [])].join(' › ')
  }
  return best.chain.map((item) => item.label).join(' › ')
}
