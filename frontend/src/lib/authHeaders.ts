import { clearOperatorToken, getOperatorToken } from '@/features/agent-teams/operatorAuth'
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
const OWN_KEY = PRODUCT_STORAGE_KEYS.ownCredential

function read(area: 'sessionStorage' | 'localStorage', key: string): string | null {
  try {
    return typeof window === 'undefined' ? null : window[area].getItem(key)?.trim() || null
  } catch {
    return null
  }
}

const rememberedNow = () => read('localStorage', REMEMBERED_KEY)

// The remembered session this page works with. It is read once per page load, so a request made just after another tab
// changed it still goes out as the person whose page this is. The change itself loads the page again (useSession.ts).
let pageSession: string | null | undefined

/** Only for tests: what loading the page does to this module. */
export function resetPageSession(): void {
  pageSession = undefined
}

const holdsOwn = () => read('sessionStorage', USER_SESSION_KEY) !== null || getOperatorToken() !== null
/** A tab that got a credential of its own never takes the remembered session by itself, also after that credential has ended. */
const asksFirst = () => read('sessionStorage', OWN_KEY) !== null
function markOwn(): void {
  try {
    window.sessionStorage.setItem(OWN_KEY, '1')
  } catch { /* Storage can be unavailable for this tab. */ }
}

/** This tab's own session; else none while it holds the Director key or must ask first; else the remembered one. */
export function getUserSession(): string | null {
  if (pageSession === undefined) {
    pageSession = rememberedNow()
    if (holdsOwn()) markOwn()  // An earlier version stored a credential without the mark.
  }
  return read('sessionStorage', USER_SESSION_KEY) ?? (asksFirst() ? null : pageSession)
}

/** Whether the session this page works with is no longer the one the browser remembers. */
export function rememberedSessionChanged(): boolean {
  return !asksFirst() && pageSession !== undefined && rememberedNow() !== pageSession
}

/** The remembered session that this tab may use only after the person agreed: its own credential has ended. */
export function sessionToAskAbout(): string | null {
  return !holdsOwn() && asksFirst() ? rememberedNow() : null
}

/** The person agreed to use this remembered session here, from the next page load. False if it is another one by now. */
export function agreeToRemembered(session: string): boolean {
  if (sessionToAskAbout() !== session) return false
  window.sessionStorage.removeItem(OWN_KEY)
  return true
}

/** One tab at a time writes or deletes the remembered session. Without locks (plain HTTP), `work` runs at once and in one step. */
async function withRememberedLock<T>(work: () => T): Promise<T> {
  const locks = navigator.locks as LockManager | undefined
  return locks ? await locks.request(REMEMBERED_KEY, work) as T : work()
}

/**
 * Store the session a sign-in returned. With `remember` all tabs share it, and this tab gives up its own session and key.
 * Answers where the session is: 'tab' also when the browser refused to keep it.
 */
export async function setUserSession(token: string, { remember = false } = {}): Promise<'browser' | 'tab'> {
  const kept = remember && await withRememberedLock(() => {
    try {
      window.localStorage.setItem(REMEMBERED_KEY, token)
    } catch { /* Storage can be unavailable for this browser. */ }
    return rememberedNow() === token
  })
  try {
    if (kept) {
      pageSession = token
      window.sessionStorage.removeItem(USER_SESSION_KEY)
      window.sessionStorage.removeItem(OWN_KEY)
      clearOperatorToken()
    } else {
      markOwn()
      window.sessionStorage.setItem(USER_SESSION_KEY, token)
    }
  } catch { /* Storage can be unavailable for this tab. */ }
  return kept ? 'browser' : 'tab'
}

/** Remove the remembered session if it still is `session`: another tab may have signed in again. */
export async function forgetRemembered(session: string): Promise<void> {
  await withRememberedLock(() => {
    try {
      if (rememberedNow() === session) window.localStorage.removeItem(REMEMBERED_KEY)
    } catch { /* Storage can be unavailable for this browser. */ }
  })
}

/** Clear the session this tab uses: at once for this tab, and then for the browser if it was the remembered one. */
export async function clearUserSession(): Promise<void> {
  const session = getUserSession()
  if (session === null) return
  if (read('sessionStorage', USER_SESSION_KEY) !== null) {
    try {
      window.sessionStorage.removeItem(USER_SESSION_KEY)
    } catch { /* Storage can be unavailable for this tab. */ }
    return
  }
  pageSession = null
  await forgetRemembered(session)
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
