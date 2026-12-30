import { clearSessionStorageValue, migrateBrowserStorage, PRODUCT_STORAGE_KEYS } from './browserStorageMigration'

// SI-A10 (#2643): who this page is. Where the factory offers remembered sessions (/auth/status), the page decides that once
// and keeps it in memory. Storage is then for the next page load: every change is read back, and anything unexpected blocks
// the page until it is loaded by hand. Without the offer the page is 'live': it reads this tab's entries at each use.

/** This tab's own entries (sessionStorage). `ask` marks a tab whose own credential has ended: it never shares by itself. */
type Own = { session: string | null; key: string | null; ask: string | null }
const ENTRIES = { session: PRODUCT_STORAGE_KEYS.userSession, key: PRODUCT_STORAGE_KEYS.operator, ask: PRODUCT_STORAGE_KEYS.askFirst }
const NAMES = Object.keys(ENTRIES) as (keyof Own)[]
const isEmpty = (own: Own) => NAMES.every((name) => own[name] === null)
/** The session that all tabs of this browser share (localStorage). Only `keep` stores one. */
const REMEMBERED_KEY = PRODUCT_STORAGE_KEYS.rememberedSession
const LOCK_WAIT_MS = 5_000

/** `remembered` is read only without own entries. Undefined: the browser refused, and this page neither shares nor follows. */
type Page = { state: 'live' } | { state: 'decided'; own: Own; remembered: string | null | undefined } | { state: 'blocked' }

const START = {
  page: { state: 'live' } as Page,
  offered: undefined as boolean | undefined,
  decidedBefore: false,
  unconfirmed: false,  // A read or change of an own entry was refused: the decision is then 'blocked'.
  stopped: false,  // The page is about to load again.
  // The session this page last read or used and that has not ended, only for the revocation. Null: there is none.
  // Undefined: the browser never let this page read it.
  lastSession: undefined as string | null | undefined,
  // The last sign-out. It counts also if the browser kept the entry. `everywhere`: it asked for every session of the person.
  answered: null as { session: string; ended: boolean; everywhere: boolean } | null,
  waiting: null as AbortController | null,  // A sign-in for all tabs that waits for the lock.
}
let my = { ...START }
/** Only for tests: what loading the page does to this module. */
export function resetPage(): void { my = { ...START } }
const listeners = new Set<() => void>()
export function subscribePage(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}
function become(page: Page): void {
  my.page = page
  for (const listener of listeners) listener()
}
/** A sign-in for all tabs that still waits for the lock is not wanted any more. */
export const cancelRemember = () => my.waiting?.abort()
function block(): void {
  cancelRemember()
  become({ state: 'blocked' })
}
export const isBlocked = () => my.page.state === 'blocked'

/** The page works with this session from now on. What the factory said about an earlier one does not count for it. */
const takes = (session: string) => Object.assign(my, { lastSession: session, answered: null })

/** From now on the page sends nothing: it is about to load again. */
export function stopPage(): void {
  my.stopped = true
  cancelRemember()
}
export const isStopped = () => my.stopped
export const maySend = () => !my.stopped && !isBlocked()
/** A page that the browser restores has its old memory, so it loads again. A blocked one stays blocked. */
export const loadsWhenRestored = () => my.page.state === 'decided' || (my.stopped && !isBlocked())

/** The own entries, or undefined when the browser refuses one: that never counts as "there is none". */
function readOwn(): Own | undefined {
  try {
    if (migrateBrowserStorage().operator !== 'pending') {
      const [session, key, ask] = NAMES.map((name) => window.sessionStorage.getItem(ENTRIES[name])?.trim() || null)
      return { session, key, ask }
    }
  } catch { /* Refused. */ }
  my.unconfirmed = true
}
function readRemembered(): string | null | undefined {
  try { return window.localStorage.getItem(REMEMBERED_KEY)?.trim() || null } catch { return undefined }
}
function write(name: keyof Own, value: string | null): void {
  if (value !== null) window.sessionStorage.setItem(ENTRIES[name], value)
  else if (name === 'key') clearSessionStorageValue('operator')
  else window.sessionStorage.removeItem(ENTRIES[name])
}

/** Undefined: refused. */
function readLive(name: keyof Own): string | null | undefined {
  try {
    if (name === 'key' && migrateBrowserStorage().operator === 'pending') my.unconfirmed = true
    return window.sessionStorage.getItem(ENTRIES[name])?.trim() || null
  } catch { my.unconfirmed = true }
}
/** An own credential is about to end. False: write the mark once more after the removal, which frees space in a full storage. */
function markFirst(): boolean {
  try {
    write('ask', '1')
    return window.sessionStorage.getItem(ENTRIES.ask) === '1'
  } catch { return false }
}
/** As before remembered sessions existed. Answers whether the browser accepted it. */
function changeLive(name: keyof Own, value: string | null): boolean {
  try { write(name, value) } catch { my.unconfirmed = true; return false }
  if (readLive(name) !== value) my.unconfirmed = true
  return true
}
/** Until the first status nothing blocks: the offer looks at `unconfirmed` and at the mark. */
function endLive(name: 'session' | 'key'): boolean {
  const asks = my.offered === undefined && (readLive(name) !== null || my.unconfirmed)  // Refused: there may be one.
  const marked = asks && markFirst()
  const cleared = changeLive(name, null)
  if (asks && !marked) changeLive('ask', '1')
  return cleared
}

/** The one way a decided page changes its own entries, and with them whom it shares. It never loads the page. False: the page is blocked. */
function change(next: Partial<Own>, remembered?: string): boolean {
  const { page } = my
  if (page.state !== 'decided') return false
  const own = { ...page.own, ...next }
  const changed = NAMES.filter((name) => own[name] !== page.own[name])
  const marked = Boolean(next.ask) && markFirst()
  try {
    for (const name of changed) if (own[name] === null) write(name, null)
    for (const name of changed) if (own[name] !== null && !(name === 'ask' && marked)) write(name, own[name])
  } catch { block(); return false }
  const now = readOwn()
  if (!now || NAMES.some((name) => now[name] !== own[name])) { block(); return false }
  become({ ...page, own, remembered: remembered ?? page.remembered })
  return true
}

/**
 * What /auth/status says about remembered sessions. The first offer decides who this page is. True: the page has to load
 * again, because it would become somebody else.
 */
export function offerRemembered(offer: boolean): boolean {
  my.offered = offer
  if (isBlocked()) return false
  if (!offer) { become({ state: 'live' }); return false }
  if (my.page.state === 'decided') return rememberedChanged()
  const own = readOwn()
  if (own?.session === null) my.lastSession = null
  else if (own && own.session !== my.answered?.session) takes(own.session)
  if (!own || my.unconfirmed) { block(); return false }
  if (my.decidedBefore && !own.session && !own.key) return true
  my.decidedBefore = true
  become({ state: 'decided', own, remembered: isEmpty(own) ? readRemembered() : null })
  return false
}

/** The session this page works with: this tab's own; else, without a key and without the mark, the remembered one. */
export function getUserSession(): string | null {
  const { page } = my
  const session = page.state === 'live' ? readLive('session')
    : page.state === 'decided' ? page.own.session ?? (isEmpty(page.own) ? page.remembered ?? null : null) : null
  if (session && session !== my.answered?.session) takes(session)
  else if (page.state === 'live' && session === null) my.lastSession = null
  return session ?? null
}

export function getKey(): string | null {
  return my.page.state === 'live' ? readLive('key') ?? null : my.page.state === 'decided' ? my.page.own.key : null
}

/** Before the first status: whether this page would share the remembered session if the factory offers it. */
export function mightShare(): boolean {
  if (my.page.state !== 'live') return false
  const own = readOwn()
  return own !== undefined && isEmpty(own) && Boolean(readRemembered())
}

/** Whether this browser was used with a factory that keeps people signed in: it remembers a session, or this tab has the mark. */
export function wasShared(): boolean {
  try { return Boolean(readRemembered() || window.sessionStorage.getItem(ENTRIES.ask)) } catch { return false }
}

/**
 * Compare with what the browser remembers now. True: another tab changed the person of this page, so it has to load again.
 * A tab with own entries does not look.
 */
export function rememberedChanged(): boolean {
  const { page } = my
  if (page.state !== 'decided' || my.stopped || page.remembered === undefined || !isEmpty(page.own)) return false
  const now = readRemembered()
  if (now === undefined) block()
  return now !== undefined && now !== page.remembered
}

/** Store the session a sign-in returned, in this tab. False: the page is blocked, and the caller ends the session. */
export function setUserSession(token: string): boolean {
  cancelRemember()
  if (my.page.state !== 'live') return change({ session: token })
  takes(token)  // The browser may refuse the next read.
  changeLive('session', token)
  return true
}

/** Remove the remembered session if it still is `session`: another tab may have signed in again. Answers whether it has certainly gone. */
function forgetNow(session: string): boolean {
  try {
    if (readRemembered() === session) window.localStorage.removeItem(REMEMBERED_KEY)
  } catch { /* The next line sees it. */ }
  const now = readRemembered()
  return now !== undefined && now !== session
}
// One tab at a time changes the remembered session. Without locks (plain HTTP) it happens at once and in one step.
const sharedLock = () => navigator.locks as LockManager | undefined

/** The same in the shared lock. A tab that holds it for more than five seconds makes that uncertain; it is then removed later. */
async function forgetRemembered(session: string): Promise<boolean> {
  const forget = () => forgetNow(session)
  const locks = sharedLock()
  const removed = locks ? locks.request(REMEMBERED_KEY, forget).catch(() => false) : forget()
  let timer: ReturnType<typeof setTimeout> | undefined
  const late = new Promise<boolean>((resolve) => { timer = setTimeout(resolve, LOCK_WAIT_MS, false) })
  return Promise.race([removed, late]).finally(() => clearTimeout(timer))
}

/** What became of a session for all tabs. The caller ends one that is 'unused' or 'blocked': then the page has not taken it. */
export type Kept = 'remembered' | 'tab' | 'unused' | 'blocked'

function keepInTab(token: string): Kept {
  clearKey()
  return setUserSession(token) ? 'tab' : 'blocked'
}
/**
 * In the shared lock and in one step. The mark is written first and removed last, so that a page that stops in between asks
 * when it is loaded again, and never takes the earlier remembered session by itself.
 */
function keep(token: string): Kept {
  if (my.page.state !== 'decided' || my.page.remembered === undefined) return keepInTab(token)
  if (!change({ session: null, key: null, ask: '1' })) return 'blocked'
  let accepted = true
  try { window.localStorage.setItem(REMEMBERED_KEY, token) } catch { accepted = false }
  const now = readRemembered()
  if (now !== undefined && now !== token) return keepInTab(token)
  if (now === token && change({ ask: null }, token)) return 'remembered'
  block()
  if (accepted) forgetNow(token)
  return 'blocked'
}
/** Store the session of a sign-in for all tabs. It waits for the lock as long as it takes, or until something else happens here. */
export async function rememberUserSession(token: string): Promise<Kept> {
  cancelRemember()
  if (!maySend()) return 'unused'
  const { signal } = my.waiting = new AbortController()
  const once = (work: (token: string) => Kept) => {
    if (signal.aborted) return 'unused'
    // A page that blocks from here on can still end this session.
    my.waiting = null
    takes(token)
    const kept = work(token)
    if (kept !== 'blocked') my.stopped = true  // The page loads as the new person. Until then it sends nothing.
    return kept
  }
  // The browser may refuse the lock itself: then nothing is stored for all tabs.
  return sharedLock()?.request(REMEMBERED_KEY, { signal }, () => once(keep)).catch(() => once(keepInTab)) ?? once(keep)
}

/** This tab's own credential has ended, so it asks before it uses the remembered session. */
const asks = () => my.page.state === 'decided' && !my.stopped && !my.page.own.session && !my.page.own.key && my.page.own.ask !== null
/** The remembered session this tab can ask about. Null also when the browser refuses to say. */
export const sessionToOffer = () => (asks() && readRemembered()) || null
/** The person goes on as `session`. False: it is another one by now, so the page asks again, or the page is blocked. */
export function continueWith(session: string): boolean {
  if (!asks()) return false
  const now = readRemembered()
  if (now === session) return change({ ask: null }, session)
  if (now === undefined) block()
  else become(my.page)
  return false
}
/** The factory refused the session this tab asks about, so it is not offered again. */
export async function dropOffer(session: string): Promise<void> {
  const gone = await forgetRemembered(session)
  if (!gone && asks()) block()
  else become(my.page)
}

/** Clear the session this page uses: at once for this page, and then for the browser if it was the remembered one. */
export async function clearUserSession(): Promise<void> {
  const session = getUserSession()
  if (my.page.state === 'live') { endLive('session'); return }
  if (my.page.state === 'blocked' || session === null) return
  const own = my.page.own.session !== null
  change({ session: null, ask: '1' })  // For the remembered one too: a page loaded while another tab holds the lock.
  if (own) return
  const gone = await forgetRemembered(session)
  if (my.page.state !== 'decided') return
  if (!gone) { block(); return }
  my.page.remembered = null
  change({ ask: null })
}

/** Both answer whether the key has changed. */
export function setKey(key: string): boolean {
  cancelRemember()
  return my.page.state === 'live' ? changeLive('key', key) : change({ key })
}
export function clearKey(): boolean {
  cancelRemember()
  return my.page.state === 'live' ? endLive('key') : getKey() !== null && change({ key: null, ask: '1' })
}

/** What the factory said about the session that this page last used. */
export function sessionAnswered(session: string, ended: boolean, everywhere = false): void {
  my.answered = { session, ended, everywhere }
  if (ended) my.lastSession = null
  become(my.page)
}
export const signOutEnded = () => my.answered?.ended
/** A blocked page repeats what the person asked for (#3016). */
export const askedEverywhere = () => my.answered?.everywhere === true
/** On a blocked page and before the first status: the session that a sign-out can still end at the factory. See `lastSession`. */
export const sessionToRevoke = () => isBlocked() || my.offered === undefined ? my.lastSession : null
