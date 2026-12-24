import { askingIsSaved, asksFirst, clearOperatorToken, getOperatorToken, resetAsking, setAskFirst } from '@/features/agent-teams/operatorAuth'
import { PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'

// #2089 (S3-b1a, step 3 plan R1): the one place that names the person's credential headers. Every request that acts
// as a Director carries exactly one credential, built here from a DirectorCredential: the Director key, or the
// signed-in person's session. A lint test (tests/auth-headers-lint.test.ts) fails on these header names anywhere else
// in src.

/** The credential a Director action is sent with: the Director key, or the signed-in person's session. */
export type DirectorCredential = { kind: 'key'; token: string } | { kind: 'session'; token: string }

export const OPERATOR_TOKEN_HEADER = 'X-Synth-City-Operator-Token'
export const USER_SESSION_HEADER = 'X-Synth-City-User-Session'

/**
 * Headers that are a credential of their own, lower-case. A request that sent one is never retried with the key
 * (#2088), and the Agent Mail session, the terminal ticket and a Bearer are separate credentials by design.
 */
export const CREDENTIAL_HEADERS = [USER_SESSION_HEADER.toLowerCase(), OPERATOR_TOKEN_HEADER.toLowerCase(),
  'x-synth-city-session-token', 'x-synth-city-terminal-token', 'authorization']

/** The one header a credential is sent as. */
export function credentialHeaders(cred: DirectorCredential): Record<string, string> {
  return cred.kind === 'session' ? { [USER_SESSION_HEADER]: cred.token } : { [OPERATOR_TOKEN_HEADER]: cred.token }
}

/** The Director credential a request's headers carry, whatever the header's letter case: the session first, else the key. */
export function sentCredential(headers: Record<string, string>): DirectorCredential | null {
  const byName = new Map(Object.entries(headers).map(([name, value]) => [name.toLowerCase(), value]))
  const session = byName.get(USER_SESSION_HEADER.toLowerCase())
  if (session) return { kind: 'session', token: session }
  const key = byName.get(OPERATOR_TOKEN_HEADER.toLowerCase())
  return key ? { kind: 'key', token: key } : null
}

/** True when the headers carry both the session and the Director key: a request that must never be sent. */
export function carriesBothCredentials(headers: Record<string, string>): boolean {
  const names = new Set(Object.keys(headers).map((name) => name.toLowerCase()))
  return names.has(USER_SESSION_HEADER.toLowerCase()) && names.has(OPERATOR_TOKEN_HEADER.toLowerCase())
}

// #2088 (S2-d1), #2643: a signed-in person's session. It lives in this tab's sessionStorage, or in localStorage when the
// person stays signed in on this computer; then all tabs share it. The Director key never leaves its tab.
const USER_SESSION_KEY = PRODUCT_STORAGE_KEYS.userSession
const REMEMBERED_KEY = PRODUCT_STORAGE_KEYS.rememberedSession
const LOCK_WAIT_MS = 5_000

/** The stored value, or null when there is none. Undefined when the browser refuses to say: that never counts as none. */
function read(area: 'sessionStorage' | 'localStorage', key: string): string | null | undefined {
  try {
    return typeof window === 'undefined' ? null : window[area].getItem(key)?.trim() || null
  } catch {
    return undefined
  }
}

function rememberedNow(): string | null | undefined {
  const stored = read('localStorage', REMEMBERED_KEY)
  if (stored !== undefined && stored !== notRemoved) notRemoved = null
  return stored
}

// The remembered session this page works with. It is read once per page load, so a request made just after another tab
// changed it still goes out as the person whose page this is. The change itself loads the page again (useSession.ts).
let pageSession: string | null | undefined
let allowed = false  // Until /auth/status says that this factory keeps people signed in, the session is not used.
// The remembered and the own session that this page gave up, until a read shows that the browser has dropped them.
let notRemoved: string | null = null
let ownNotRemoved: string | null = null
let lastOwn: string | null = null  // This tab's own session as it was last read or written.

export function allowRemembered(allow: boolean): void {
  allowed = allow
}

/** Only for tests: what loading the page does to this module. */
export function resetPageSession(): void {
  pageSession = undefined
  allowed = false
  notRemoved = null
  ownNotRemoved = null
  lastOwn = null
  resetAsking()
}

/** This tab's own session. One that the tab gave up is removed here: each look tries again until the browser has dropped it. */
function ownSession(): string | null {
  let stored = read('sessionStorage', USER_SESSION_KEY)
  if (ownNotRemoved !== null && (stored === ownNotRemoved || stored === undefined)) {
    try { window.sessionStorage.removeItem(USER_SESSION_KEY) } catch { /* The next line sees it. */ }
    stored = read('sessionStorage', USER_SESSION_KEY)
  }
  if (stored !== undefined) {
    lastOwn = stored
    if (stored !== ownNotRemoved) ownNotRemoved = null
  }
  return ownNotRemoved === null ? lastOwn : null
}
function giveUpOwnSession(): void {
  ownNotRemoved = ownSession() ?? ownNotRemoved
  ownSession()
}
const holdsOwn = () => ownSession() !== null || getOperatorToken() !== null
/** A tab with a credential of its own never takes the remembered session by itself, also after that credential has ended. */
const mayShare = () => !holdsOwn() && !asksFirst()

/** This tab's own session; else none while it holds the Director key or must ask first; else the remembered one. */
export function getUserSession(): string | null {
  if (pageSession === undefined) pageSession = rememberedNow() ?? null
  return ownSession() ?? (allowed && mayShare() ? pageSession : null)
}

/** Whether this page would use a remembered session if the factory allows it. */
export const wouldShare = () => mayShare() && Boolean(pageSession)

/** Whether the session this page works with is no longer the one the browser remembers. */
export function rememberedSessionChanged(): boolean {
  const now = rememberedNow()
  return mayShare() && pageSession !== undefined && now !== undefined && now !== pageSession
}

/** The remembered session that this tab may use only after the person agreed: its own credential has ended. */
export function sessionToAskAbout(): string | null {
  const session = rememberedNow() ?? null
  return !holdsOwn() && ownNotRemoved === null && asksFirst() && session !== notRemoved ? session : null
}

/** The person agreed to use this remembered session here, from the next page load. False if it is another one by now. */
export function agreeToRemembered(session: string): boolean {
  if (sessionToAskAbout() !== session) return false
  setAskFirst(false)
  return true
}

/** Whether the browser may still hold this session, although this page signed out of it. */
export const mayBeRemembered = (session: string) => notRemoved === session || ownNotRemoved === session

/** Whether loading the page again keeps this tab from a session it must not take by itself, its own old one included. */
export const safeToLoad = () => (holdsOwn() || (askingIsSaved() && notRemoved === null)) && ownNotRemoved === null

/** One tab at a time writes or deletes the remembered session. Without locks (plain HTTP), `work` runs at once and in one step. */
async function withRememberedLock<T>(work: () => T): Promise<T> {
  const locks = navigator.locks as LockManager | undefined
  return locks ? await locks.request(REMEMBERED_KEY, work) as T : work()
}

/**
 * Store the session a sign-in returned. With `remember` all tabs share it, and this tab gives up its own session and key.
 * If the browser does not drop that session, this tab stays signed out: it cannot load again safely as the new person.
 * Answers where the session is: 'tab' also when the browser refused to keep it.
 */
export async function setUserSession(token: string, { remember = false } = {}): Promise<'browser' | 'tab'> {
  const kept = remember && allowed && await withRememberedLock(() => {
    try {
      window.localStorage.setItem(REMEMBERED_KEY, token)
      if (rememberedNow() === token) return true
      window.localStorage.removeItem(REMEMBERED_KEY)  // Not confirmed, so the session must not stay here unnoticed.
    } catch { /* Storage can be unavailable for this browser. */ }
    return false
  })
  if (kept) {
    pageSession = token
    giveUpOwnSession()
    clearOperatorToken()
    setAskFirst(ownNotRemoved !== null)
    return 'browser'
  }
  try {
    window.sessionStorage.setItem(USER_SESSION_KEY, token)
    lastOwn = token
    ownNotRemoved = null
  } catch {
    setAskFirst(true)  // Refused: the tab must not go on as the remembered person instead, or as the person before.
    if (allowed) giveUpOwnSession()
  }
  return 'tab'
}

/**
 * Remove the remembered session if it still is `session`: another tab may have signed in again. Answers whether it is
 * gone. A tab that holds the lock for more than five seconds makes that uncertain; the removal then still happens later.
 */
export async function forgetRemembered(session: string): Promise<boolean> {
  const removed = withRememberedLock(() => {
    try {
      if (rememberedNow() === session) window.localStorage.removeItem(REMEMBERED_KEY)
    } catch { /* Storage can be unavailable for this browser. */ }
    const now = rememberedNow()
    return now !== undefined && now !== session
  }).catch(() => false)
  let timer: ReturnType<typeof setTimeout> | undefined
  const late = new Promise<boolean>((resolve) => { timer = setTimeout(resolve, LOCK_WAIT_MS, false) })
  return Promise.race([removed, late]).finally(() => clearTimeout(timer))
}

/**
 * Clear the session this tab uses: at once for this tab, and then for the browser if it was the remembered one. Until the
 * browser has dropped that one, this tab does not use it again (see mayBeRemembered).
 */
export async function clearUserSession(): Promise<void> {
  const session = getUserSession()
  if (session === null) return
  if (ownSession() !== null) {
    giveUpOwnSession()
    setAskFirst(true)
    return
  }
  pageSession = null
  notRemoved = session
  setAskFirst(true)
  if (await forgetRemembered(session)) setAskFirst(false)
}

/** The credential this tab holds now: the session when one is stored, else the stored Director key, else none. */
export function storedCredential(): DirectorCredential | null {
  const session = getUserSession()
  if (session) return { kind: 'session', token: session }
  const key = getOperatorToken()
  return key ? { kind: 'key', token: key } : null
}

/**
 * The credential for a Director key a page holds (stored, or just typed into its own prompt): the signed-in person's
 * session instead while one is stored, so the page never sends the key beside the session (R1, session first).
 */
export function credentialFor(key: string): DirectorCredential {
  const session = getUserSession()
  return session ? { kind: 'session', token: session } : { kind: 'key', token: key }
}
