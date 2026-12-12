import { getOperatorToken } from '@/features/agent-teams/operatorAuth'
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

// #2088 (S2-d1): a signed-in person's session. Like the Director key it lives in this tab's sessionStorage only.
const USER_SESSION_KEY = PRODUCT_STORAGE_KEYS.userSession

export function getUserSession(): string | null {
  try {
    return typeof window === 'undefined' ? null : window.sessionStorage.getItem(USER_SESSION_KEY)?.trim() || null
  } catch {
    return null
  }
}

export function setUserSession(token: string): void {
  try {
    window.sessionStorage.setItem(USER_SESSION_KEY, token)
  } catch { /* Storage can be unavailable for this tab. */ }
}

export function clearUserSession(): void {
  try {
    window.sessionStorage.removeItem(USER_SESSION_KEY)
  } catch { /* Storage can be unavailable for this tab. */ }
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
