import { useEffect, useRef, useSyncExternalStore } from 'react'
import { type NavigateFunction, useLocation, useNavigate } from 'react-router-dom'
import { clearNavStorage, holdPages, pageOwner, releasePages, setPageOwner, waitingPerson } from '@/components/layout/navTable'
import { recentsCleared } from '@/components/layout/recentPages'
import { clearOperatorToken, getOperatorToken, subscribeOperatorToken } from '@/features/agent-teams/operatorAuth'
import {
  afterSignins, ApiHttpError, clearUserSession, getUserSession, setSigninEnabled, signedIn, signedInForAllTabs, SIGNIN_REQUIRED_EVENT, signOutRunning, stopSending,
} from '@/lib/api'
import { storedCredential } from '@/lib/authHeaders'
import { cancelRemember, isBlocked, loadsWhenRestored, mightShare, offerRemembered, rememberedChanged, resetPage, sessionToOffer, wasShared } from '@/lib/pageCredential'
import { loadPage } from '@/lib/pageLoad'
import { fetchAuthStatus, fetchMe, sameOriginPath } from './api'
import type { AuthStatus, UserIdentity } from './types'

// #2088 (S2-d1): what the page knows about sign-in. With sign-in off nothing here changes a page or adds a header.
// #2220 (V1 review 1038): `credential` names the exact credential held, so replacing one of the same kind is a change;
// `known` is whether the permissions read for that credential has finished and succeeded. Until then nothing is known.
// #2221: `statusFailed` is whether the first /auth/status read ended with an error or a malformed reply. An answer sets `status`.
// `identityReadFinished` also covers an error or unusable identity for the current credential.
type AuthState = {
  status: AuthStatus | null; me: UserIdentity | null; session: boolean; key: boolean; credential: string | null; known: boolean
  statusFailed: boolean
  identityReadFinished: boolean
  /** The page to open when the person has read that their sign-in is for this tab only (#2958). */
  tabOnlyPath: string | null
  /** The page is about to load again. */
  leaving: boolean
}

function heldCredential(): string | null {
  const held = storedCredential()
  return held ? `${held.kind}:${held.token}` : null
}

function initialState(): AuthState {
  return {
    status: null, me: null, session: getUserSession() !== null, key: getOperatorToken() !== null,
    credential: heldCredential(), known: false, statusFailed: false, identityReadFinished: false, tabOnlyPath: null, leaving: false,
  }
}

const STATUS_WAIT_MS = 5_000
let state: AuthState = initialState()
const listeners = new Set<() => void>()

function update(next: Partial<AuthState>): void {
  state = { ...state, ...next }
  for (const listener of listeners) listener()
}

/** Re-read the stored credentials (after sign-in, sign-out, or a key entered or cleared elsewhere on the page). */
export function refreshCredentials(): void {
  const session = getUserSession() !== null
  const key = getOperatorToken() !== null
  const credential = heldCredential()
  // A different credential (even of the same kind) makes the identity unknown until it is read for that credential.
  update({ session, key, credential, ...(credential !== state.credential ? { me: null, known: false, identityReadFinished: false } : {}) })
}

/**
 * The last step of every way to sign in: open `path` as this person, and forget a Director key this tab had (R9).
 * `remember` keeps them signed in for all tabs of this browser, where the factory offers that.
 */
export function finishSignin(session: string, path: string, navigate: NavigateFunction, remember = false, userId?: number): void | Promise<void> {
  // #3004: with required sign-in the lists say whose they are, and the id decides. Before the status, the page does not
  // know whether sign-in is required: a list that has an id then waits for applyStatus.
  const required = state.status?.remembered_sessions === true
  const owner = pageOwner()
  const byId = owner !== null && userId !== undefined
  const another = byId ? owner !== userId : isAnotherPerson(userId)
  const before = state.status === null && !byId ? { held: state.credential !== null, shared: wasShared() } : null
  if (remember && required) return finishForAllTabs(session, path, another, userId)
  clearOperatorToken()
  signedIn(session)
  if (state.status === null && !isBlocked() && userId !== undefined) {
    holdPages(userId)
    recentsCleared()
  }
  if (before) void forgetPagesLater(before.held, before.shared)
  else if (required && !isBlocked()) takeOverPages(another, userId)
  refreshCredentials()
  goAsNewPerson(path, navigate)
}

async function finishForAllTabs(session: string, path: string, another: boolean, userId: number | undefined): Promise<void> {
  const kept = await signedInForAllTabs(session)
  if (kept === 'unused' || kept === 'blocked') return
  takeOverPages(another, userId)
  stopSending()
  if (kept === 'tab') update({ tabOnlyPath: path })
  else load(path)
}

/**
 * The browser keeps the old page until the factory answers the load. So the pages of the person before close now, and their
 * terminals with them.
 */
function load(path?: string): void {
  update({ leaving: true })
  afterSignins(() => loadPage(path))
}

/** Whether somebody else was signed in here, or is the one this tab asks about. A person who is not known counts as another. */
function isAnotherPerson(userId: number | undefined): boolean {
  if (state.status?.remembered_sessions !== true) return false
  return state.credential === null ? sessionToOffer() !== null : state.me === null || state.me.user_id !== userId
}
/** The recent pages and the open sections belong to the person before. */
function forgetPages(): void {
  clearNavStorage()
  recentsCleared()
}

/** Drop the lists of somebody else, and keep whose they are now. */
function takeOverPages(another: boolean, userId: number | undefined): void {
  if (another) forgetPages()
  if (userId !== undefined) setPageOwner(userId)
}

/** The person this tab acts as has this id. A list with another id goes; a list with none becomes theirs. */
function claimPages(userId: number): void {
  takeOverPages((pageOwner() ?? userId) !== userId, userId)
}

/** The status says what happens to a person who waits: with required sign-in the lists are theirs, else nothing changes. */
function decideWaiting(required: boolean): void {
  const waiting = waitingPerson()
  if (waiting === null) return
  if (required) claimPages(waiting)
  else {
    releasePages()
    recentsCleared()
  }
}

/** The same when the person signed in before the status came: they do not wait for it. Without a status, what the browser shows counts. */
async function forgetPagesLater(held: boolean, shared: boolean): Promise<void> {
  const offered = await remembersSessions()
  if (offered === undefined ? shared : offered && (held || shared)) forgetPages()
}

/** Whether the factory keeps people signed in. A page that comes back from GitHub may not know it yet. Undefined: no answer in five seconds. */
export async function remembersSessions(): Promise<boolean | undefined> {
  if (state.status === null) {
    let look = () => {}
    const answered = new Promise<void>((resolve) => { look = () => { if (state.status !== null || state.statusFailed) resolve() } })
    listeners.add(look)
    void requestAuthRefresh('credential')
    await Promise.race([answered, new Promise((resolve) => { setTimeout(resolve, STATUS_WAIT_MS) })])
    listeners.delete(look)
  }
  return state.status ? state.status.remembered_sessions === true : undefined
}

/**
 * Go to `path` as whoever this tab has just become (#2643). The page is loaded, not only shown: that closes the previous
 * person's terminals and drops the caches, Mail tokens and late answers together. Without remembered sessions, as before.
 */
export function goAsNewPerson(path: string, navigate: NavigateFunction): void {
  if (isBlocked()) return
  if (state.status?.remembered_sessions !== true) { void navigate(path, { replace: true }); return }
  stopSending()
  load(path)
}

/**
 * Follow another tab that signed in or out. A page that the browser restores (Back) has the memory of an earlier time, so it
 * loads again too.
 */
function followOtherTabs(event?: Event): boolean {
  const restored = (event as PageTransitionEvent | undefined)?.persisted === true
  return (restored ? loadsWhenRestored() : rememberedChanged()) && loadAgain()
}

/** Not while a sign-out runs here: that would cut off its revocation. It loads the page itself when it is done. */
function loadAgain(): boolean {
  if (signOutRunning()) return false
  stopSending()
  // Whoever was asked to sign in here is signed in now, so the page they wanted opens.
  const { pathname, search } = window.location
  const path = pathname === '/sign-in' ? sameOriginPath(new URLSearchParams(search).get('returnTo')) : undefined
  load(path)
  return true
}

/** Take a fresh /auth/status: a session from when sign-in was on is never sent to a factory that has it off. */
function applyStatus(next: AuthStatus): void {
  const somebodyElse = offerRemembered(next.signin_enabled && next.remembered_sessions === true)
  if (!next.signin_enabled && getUserSession() !== null) void clearUserSession()
  setSigninEnabled(next.signin_enabled)
  update({ status: next })
  refreshCredentials()
  decideWaiting(next.remembered_sessions === true)
  if (somebodyElse) loadAgain()
}

const validStatus = (value: unknown): value is AuthStatus =>
  typeof value === 'object' && value !== null && typeof (value as AuthStatus).signin_enabled === 'boolean'

// #2220 (V1 review 1038): the one path that reads /auth/status and /auth/me, one round at a time. Each 403 sends one
// PERMISSIONS_REFRESH_EVENT before it is answered (lib/api.ts), so a round counts the events it sees and the refusals
// of its own reads: a refusal it did not cause asks for one more round, and its own refusal never repeats it.
let running: Promise<void> | null = null
let queued = false
let refusalsSeen = 0
let ownRefusals = 0
// The credential the running round reads for; a credential change to it needs no further round.
let roundCredential: string | null = null

function countOwnRefusal(error: unknown): void {
  if (error instanceof ApiHttpError && error.status === 403) ownRefusals++
}

/**
 * One round (R3): /auth/status, then /auth/me when sign-in is on and a credential is held (with the emergency key the
 * key goes on that read). While the round runs, after a failed or malformed answer, or if the credential changed
 * meanwhile, the permissions stay unknown, which enables everything. A malformed status changes nothing.
 */
async function readAuth(withStatus: boolean): Promise<void> {
  refreshCredentials()
  roundCredential = state.credential
  update({ known: false })
  let signinEnabledNow: boolean
  if (withStatus) {
    let next: unknown
    try { next = await fetchAuthStatus() } catch (error) { countOwnRefusal(error); update({ statusFailed: true }); return }
    if (!validStatus(next)) { update({ statusFailed: true }); return }
    // V1 review 1041: a reply read for a credential that has since changed is discarded before it can change anything
    // (a sign-in-off status would clear the newer session); the round runs again for the credential held now.
    if (heldCredential() !== roundCredential) { queued = true; return }
    applyStatus(next)
    roundCredential = state.credential
    signinEnabledNow = next.signin_enabled
  } else {
    signinEnabledNow = state.status?.signin_enabled === true
  }
  if (!signinEnabledNow) { update({ known: true }); return }
  const credential = state.credential
  if (credential === null) { update({ me: null, known: true }); return }
  try {
    const me = await fetchMe()
    if (state.credential !== credential) return
    // #3004: the first read for a list, and a person who did not sign in on this page. Not after another tab has changed
    // the remembered person: then the answer is about somebody who has left.
    if (state.status?.remembered_sessions === true && me.credential === 'session' && !rememberedChanged()) {
      claimPages(me.user_id)
    }
    update({ me, known: true, identityReadFinished: true })
  } catch (error) {
    countOwnRefusal(error)
    if (state.credential === credential) update({ me: null, identityReadFinished: true })
  }
}

/**
 * Read the permissions again. A request made while a round runs is served by one more round afterwards: always for a
 * change (focus, a users or Directors write, a new credential), and for a 403 only if that 403 was not the round's own.
 */
export function requestAuthRefresh(cause: 'change' | 'credential' | 'refusal' = 'change'): Promise<void> {
  if (running) {
    if (cause === 'refusal') refusalsSeen++
    else if (cause === 'change' || heldCredential() !== roundCredential) queued = true
    return running
  }
  queued = false
  refusalsSeen = 0
  ownRefusals = 0
  // A new credential with the status already known needs only the identity; with no credential that is no request at all.
  running = readAuth(cause !== 'credential' || state.status === null).finally(() => {
    running = null
    if (queued || refusalsSeen > ownRefusals) void requestAuthRefresh()
  })
  return running
}

/** #2220 (R3): read again whether sign-in is on and who this tab acts as. */
export function refreshAuth(): Promise<void> {
  return requestAuthRefresh()
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  const unsubscribeKey = subscribeOperatorToken(refreshCredentials)
  return () => { listeners.delete(listener); unsubscribeKey() }
}

export function useAuthState(): AuthState {
  return useSyncExternalStore(subscribe, () => state, () => state)
}

/**
 * #2221: whether the app-wide reads (projects, presets, providers) wait. With no credential they wait for the first
 * /auth/status, and after it only while sign-in is on. A status read that fails or is malformed holds nothing, and a
 * session or a key held ends the wait. This also starts that first read, which joins any read already running.
 */
export function useReadsHeld(): boolean {
  const { status, credential, statusFailed } = useAuthState()
  const unknown = credential === null && status === null && !statusFailed
  useEffect(() => { if (unknown) void requestAuthRefresh('credential') }, [unknown])
  return credential === null && (status === null ? !statusFailed : status.signin_enabled)
}

/** Whether the pages wait (#2643): this tab would use the remembered session, and the factory has not said yet if it may. */
export function useSharedSessionPending(): boolean {
  // Only this answer, not the whole state: the layout must not be drawn again for every change of it.
  return useSyncExternalStore(subscribe, () => state.leaving || (state.status === null && !state.statusFailed && mightShare()), () => false)
}

/** Set while the page says that the sign-in is for this tab only. */
export function useTabOnlyPath(): string | null {
  return useSyncExternalStore(subscribe, () => state.tabOnlyPath, () => null)
}

/** Only for tests: forget what an earlier render learnt. */
export function resetAuthState(): void {
  resetPage()
  state = initialState()
  running = null
  queued = false
  refusalsSeen = 0
  ownRefusals = 0
  roundCredential = null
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
  const { status, session, key, credential } = useAuthState()
  const here = `${location.pathname}${location.search}${location.hash}`
  const onSigninPage = SIGNIN_PATHS.includes(location.pathname)

  // #2220 (V1 review 1038): the status and identity are read through the one coordinated path, on page load and again
  // whenever the credential held changes. An unknown status changes nothing: the reads behind it answer for themselves.
  useEffect(() => { void requestAuthRefresh('credential') }, [credential])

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
      if (followOtherTabs()) return
      const now = latest.current
      if (!now.onSigninPage) void navigate(signInPath(now.here, now.session ? 'signed_out' : undefined), { replace: true })
      refreshCredentials()
    }
    window.addEventListener(SIGNIN_REQUIRED_EVENT, onSigninRequired)
    return () => window.removeEventListener(SIGNIN_REQUIRED_EVENT, onSigninRequired)
  }, [navigate])

  // A sleeping tab can miss the storage event, so it compares again when it is shown.
  useEffect(() => {
    const mounted = new AbortController()
    window.addEventListener('storage', followOtherTabs, mounted)
    window.addEventListener('pageshow', followOtherTabs, mounted)
    document.addEventListener('visibilitychange', followOtherTabs, mounted)
    // The person closes or reloads the page: a sign-in that waits for the lock is not wanted any more.
    window.addEventListener('pagehide', cancelRemember, mounted)
    return () => mounted.abort()
  }, [])
}
