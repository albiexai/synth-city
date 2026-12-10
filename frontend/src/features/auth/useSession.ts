import { useEffect, useRef, useSyncExternalStore } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { getOperatorToken, subscribeOperatorToken } from '@/features/agent-teams/operatorAuth'
import { clearUserSession, getUserSession, setSigninEnabled, SIGNIN_REQUIRED_EVENT } from '@/lib/api'
import { fetchAuthStatus, fetchMe, sameOriginPath } from './api'
import type { AuthStatus, UserIdentity } from './types'

// #2088 (S2-d1): what the page knows about sign-in. With sign-in off nothing here changes a page or adds a header.
type AuthState = { status: AuthStatus | null; me: UserIdentity | null; session: boolean; key: boolean }

let state: AuthState = { status: null, me: null, session: getUserSession() !== null, key: getOperatorToken() !== null }
const listeners = new Set<() => void>()

function update(next: Partial<AuthState>): void {
  state = { ...state, ...next }
  for (const listener of listeners) listener()
}

/** Re-read the stored credentials (after sign-in, sign-out, or a key entered or cleared elsewhere on the page). */
export function refreshCredentials(): void {
  const session = getUserSession() !== null
  const key = getOperatorToken() !== null
  update({ session, key, ...(session || key ? {} : { me: null }) })
}

/** Take a fresh /auth/status: a session from when sign-in was on is never sent to a factory that has it off. */
function applyStatus(next: AuthStatus): void {
  if (!next.signin_enabled && getUserSession() !== null) clearUserSession()
  setSigninEnabled(next.signin_enabled)
  update({ status: next })
  refreshCredentials()
}

/**
 * #2220 (R3): read again whether sign-in is on and who this tab acts as, for the permissions refresh. /auth/me is read
 * only with sign-in on and a credential held; with the emergency key the key goes on that read. A failed read leaves
 * the identity unknown, which enables everything.
 */
export async function refreshAuth(): Promise<void> {
  let next: AuthStatus
  try { next = await fetchAuthStatus() } catch { return }
  applyStatus(next)
  if (!next.signin_enabled || (!state.session && !state.key)) return
  try { update({ me: await fetchMe() }) } catch { update({ me: null }) }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  const unsubscribeKey = subscribeOperatorToken(refreshCredentials)
  return () => { listeners.delete(listener); unsubscribeKey() }
}

export function useAuthState(): AuthState {
  return useSyncExternalStore(subscribe, () => state, () => state)
}

/** Only for tests: forget what an earlier render learnt. */
export function resetAuthState(): void {
  state = { status: null, me: null, session: getUserSession() !== null, key: getOperatorToken() !== null }
  for (const listener of listeners) listener()
}

export const SIGNIN_PATHS = ['/sign-in', '/auth/callback']

export function signInPath(returnTo: string, reason?: 'signed_out'): string {
  const query = new URLSearchParams({ returnTo: sameOriginPath(returnTo) })
  if (reason) query.set('reason', reason)
  return `/sign-in?${query}`
}

/**
 * Read whether sign-in is on, once per page load, and send a person with no credential to the sign-in page. A request
 * that answers 401 signin_required (or an ended session) sends them there too, with "You've been signed out" when
 * they had a session. With sign-in off this only reads /auth/status.
 */
export function useSessionGate(): void {
  const navigate = useNavigate()
  const location = useLocation()
  const { status, session, key } = useAuthState()
  const here = `${location.pathname}${location.search}${location.hash}`
  const onSigninPage = SIGNIN_PATHS.includes(location.pathname)

  useEffect(() => {
    let current = true
    fetchAuthStatus().then((next) => {
      if (current) applyStatus(next)
    }, () => { /* An unknown status changes nothing: the reads behind it answer for themselves. */ })
    return () => { current = false }
  }, [])

  // #2220 (R3): /auth/me once sign-in is known on and a credential is held: the session, or the emergency key, which
  // goes on this one read.
  useEffect(() => {
    if (!status?.signin_enabled || (!session && !key)) return
    let current = true
    fetchMe().then((me) => { if (current) update({ me }) }, () => { /* 401 arrives as SIGNIN_REQUIRED_EVENT. */ })
    return () => { current = false }
  }, [status?.signin_enabled, session, key])

  // The page as it is now, for the handlers below. Only a page load (sign-in found on) redirects by itself; a session
  // or key that ends later redirects from where it ended (the event below, Sign out, Forget key).
  const latest = useRef({ here, onSigninPage, session, key })
  useEffect(() => { latest.current = { here, onSigninPage, session, key } })

  useEffect(() => {
    const now = latest.current
    if (status?.signin_enabled && !now.session && !now.key && !now.onSigninPage) void navigate(signInPath(now.here), { replace: true })
  }, [status?.signin_enabled, navigate])

  useEffect(() => {
    const onSigninRequired = () => {
      const now = latest.current
      if (!now.onSigninPage) void navigate(signInPath(now.here, now.session ? 'signed_out' : undefined), { replace: true })
      refreshCredentials()
    }
    window.addEventListener(SIGNIN_REQUIRED_EVENT, onSigninRequired)
    return () => window.removeEventListener(SIGNIN_REQUIRED_EVENT, onSigninRequired)
  }, [navigate])
}
