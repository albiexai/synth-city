import { afterSignins, anonymousApiClient, apiClient } from '@/lib/api'
import { credentialHeaders } from '@/lib/authHeaders'
import type { AuthStatus, PendingSignin, UserIdentity, WebSession, WebStart } from './types'

// #2088 (S2-d1): the browser half of the web flow (step 2 plan R3). The browser makes the PKCE verifier and a nonce and
// keeps both in this tab; the server signs the state and checks the verifier before it calls GitHub.
const PENDING_KEY = 'synthCitySigninPending'

export const fetchAuthStatus = () => anonymousApiClient<AuthStatus>('auth/status')
export const fetchMe = () => apiClient<UserIdentity>('auth/me')
/** Whose session this is, for the question "Continue as …" (#2958). The one request that carries it before the person agrees. */
export const fetchMeAs = (session: string) =>
  apiClient<UserIdentity>('auth/me', { headers: credentialHeaders({ kind: 'session', token: session }) })

// Two names: a page of an earlier version knows only the second, and must not take the first for it.
const ENDED_KEYS = { session: 'synthCityEndedSession', everywhere: 'synthCityEndedEverywhere' }
export type Ended = keyof typeof ENDED_KEYS
/** The factory confirmed a sign-out. Only the next page of this tab may say so: an address proves nothing. */
export function noteEnded(what: Ended): void {
  try { window.sessionStorage.setItem(ENDED_KEYS[what], '1') } catch { /* Then the page says nothing. */ }
}
/** True once for each note. The note is gone before anybody reads the message. */
export function takeEnded(what: Ended): boolean {
  try {
    const noted = window.sessionStorage.getItem(ENDED_KEYS[what]) !== null
    window.sessionStorage.removeItem(ENDED_KEYS[what])
    return noted && window.sessionStorage.getItem(ENDED_KEYS[what]) === null
  } catch { return false }
}

export function base64url(bytes: Uint8Array): string {
  let text = ''
  for (const byte of bytes) text += String.fromCharCode(byte)
  return btoa(text).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

const random = (length: number) => base64url(crypto.getRandomValues(new Uint8Array(length)))

export async function challengeOf(verifier: string): Promise<string> {
  return base64url(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))))
}

/** A path on this site to return to after sign-in, or "/". Never another origin ("//host", "/\host" or a URL). */
export function sameOriginPath(value: string | null | undefined): string {
  if (!value || !value.startsWith('/') || value.startsWith('//') || value.startsWith('/\\')) return '/'
  try {
    const url = new URL(value, window.location.origin)
    // Dot segments can resolve "/.//host" to the path "//host", which a browser reads as another origin.
    if (url.origin !== window.location.origin || url.pathname.startsWith('//')) return '/'
    return `${url.pathname}${url.search}${url.hash}`
  } catch {
    return '/'
  }
}

export function readPending(): PendingSignin | null {
  try {
    const value = JSON.parse(window.sessionStorage.getItem(PENDING_KEY) ?? 'null')
    return value && typeof value.verifier === 'string' && typeof value.nonce === 'string' && typeof value.challenge === 'string'
      ? { verifier: value.verifier, nonce: value.nonce, challenge: value.challenge, returnTo: sameOriginPath(value.returnTo), remember: value.remember === true }
      : null
  } catch {
    return null
  }
}

export function clearPending(): void {
  try {
    window.sessionStorage.removeItem(PENDING_KEY)
  } catch { /* Storage can be unavailable for this tab. */ }
}

/** Start the web flow and go to GitHub. `selectAccount` asks GitHub to let the person pick another account. */
export async function startWebSignin(returnTo: string, selectAccount = false, remember = false): Promise<void> {
  const verifier = random(48)
  const nonce = random(24)
  const challenge = await challengeOf(verifier)
  window.sessionStorage.setItem(PENDING_KEY, JSON.stringify({ verifier, nonce, challenge, returnTo: sameOriginPath(returnTo), ...(remember && { remember }) }))
  const { authorize_url } = await anonymousApiClient<WebStart>('auth/github/web/start', {
    method: 'POST', body: JSON.stringify({ nonce, code_challenge: challenge, select_account: selectAccount }),
  })
  afterSignins(() => window.location.assign(authorize_url))
}

/** The nonce and challenge a signed state carries: `base64url(nonce|challenge|expires).signature`. Null when unreadable. */
export function stateClaims(state: string): { nonce: string; challenge: string } | null {
  const payload = state.split('.')[0]
  if (!/^[A-Za-z0-9_-]{1,512}$/.test(payload)) return null
  try {
    const parts = atob(payload.replace(/-/g, '+').replace(/_/g, '/')).split('|')
    return parts.length === 3 ? { nonce: parts[0], challenge: parts[1] } : null
  } catch {
    return null
  }
}

export const completeWebSignin = (code: string, state: string, verifier: string, remember = false) =>
  anonymousApiClient<WebSession>('auth/github/web/complete', { method: 'POST', body: JSON.stringify({ code, state, code_verifier: verifier, ...(remember && { remember }) }) })

/** Exchange a one-time code from the factory's own computer for a session. */
export const completeLocalSignin = (code: string, remember = false) =>
  anonymousApiClient<WebSession>('auth/local/complete', { method: 'POST', body: JSON.stringify({ code, client: 'browser', ...(remember && { remember }) }) })
