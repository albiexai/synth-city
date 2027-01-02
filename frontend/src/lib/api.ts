import { assertBrowserNativeRequest } from '@/features/native-settings/surfaceRegistry'
import { getOperatorToken } from '@/features/agent-teams/operatorAuth'
import {
  carriesBothCredentials, credentialHeaders, type DirectorCredential, sentCredential, storedCredential,
} from './authHeaders'
import { API_BASE_URL } from './constants'
import {
  cancelRemember, clearUserSession, getUserSession, isStopped, type Kept, maySend, rememberUserSession, sessionAnswered,
  sessionToRevoke, setUserSession, stopPage,
} from './pageCredential'

export { clearUserSession, getUserSession, setUserSession } from './pageCredential'

const READ_METHODS = new Set(['GET', 'HEAD', 'OPTIONS'])

// #1173: pages that show server data read it again at once after a write the user made. A write that succeeds
// calls notifyApiWrite. The shared reads register one listener. Every fetch that writes outside this file calls it too.
// The endpoint is given when the writer knows it, so a reader can find what the write touched.
const writeListeners = new Set<(endpoint?: string) => void>()
export function onApiWrite(listener: (endpoint?: string) => void) {
  writeListeners.add(listener)
  return () => { writeListeners.delete(listener) }
}
/** Call after a write request succeeded. A read (GET, HEAD, OPTIONS) does nothing. */
export function notifyApiWrite(method?: string, endpoint?: string) {
  if (READ_METHODS.has((method ?? 'GET').toUpperCase())) return
  writeListeners.forEach((listener) => listener(endpoint))
}

/** Sent on this window when a request needs sign-in: the session (if any) has already been cleared. */
export const SIGNIN_REQUIRED_EVENT = 'synth-city:signin-required'
const SIGNIN_REQUIRED_CODES = new Set(['signin_required', 'user_session_invalid', 'local_session_requires_local_request'])
/** Sent on this window on a 403: the person's permissions may have changed, so whoever holds them reads them again (R4). */
export const PERMISSIONS_REFRESH_EVENT = 'synth-city:permissions-refresh'

// R4: the sign-in redirect goes out once. Set when SIGNIN_REQUIRED_EVENT is sent; reset at sign-in (signedIn), and when a
// request carrying the credential this tab still holds succeeds (a person who went on with the emergency key).
let signinRedirectSent = false

/** Store the session a sign-in returned, and allow the next sign-in redirect (R4). */
export function signedIn(session: string): void {
  if (!setUserSession(session)) discardSession(session)
  signinRedirectSent = false
}

/** The same for all tabs of this browser (#2958). A session that this page does not take is ended at once. */
export async function signedInForAllTabs(session: string): Promise<Kept> {
  const kept = signingOut ? 'unused' : await rememberUserSession(session)
  if (kept === 'unused' || kept === 'blocked') discardSession(session, kept === 'unused')
  return kept
}

/**
 * Whether the credential a request carried is still the one this tab holds (R4): an older answer never acts on a newer
 * one. A request that carried nothing matches only while nothing is held (V1 review 1033): its refusal never evaluated a
 * key stored since.
 */
function stillStored(sent: DirectorCredential | null): boolean {
  const session = getUserSession()
  if (sent?.kind === 'session') return session === sent.token
  return session === null && getOperatorToken() === (sent?.token ?? null)
}

/**
 * The one credential a request carries: the stored session, else the stored emergency key, never both. Reads need a
 * credential too, so a held key goes on every request.
 */
function storedCredentialHeaders(): Record<string, string> {
  const credential = storedCredential()
  return credential ? credentialHeaders(credential) : {}
}

/**
 * The headers a request is sent with: this tab's own (content type, stored credential, scope user), then the caller's.
 * A caller's header replaces this tab's header of the same name, whatever its letter case, so a name is never sent
 * twice.
 */
function mergeHeaders(own: Record<string, string>, callers: HeadersInit | undefined): Record<string, string> {
  const given = callers instanceof Headers || Array.isArray(callers) ? Object.fromEntries(new Headers(callers).entries()) : callers ?? {}
  const merged = { ...own }
  for (const name of Object.keys(given)) {
    for (const ownName of Object.keys(merged)) if (ownName.toLowerCase() === name.toLowerCase()) delete merged[ownName]
  }
  return { ...merged, ...given }
}

/**
 * A request that would carry both the session and the Director key (#2089, step 3 plan R1). The session is the
 * credential while one is stored, and every Director action asks for it first, so this only stops a caller that still
 * hands in a key it got before sign-in. The request never reaches the network.
 */
export class CredentialConflictError extends Error {
  constructor() {
    super('A request may carry the session or the Director key, never both.')
    this.name = 'CredentialConflictError'
  }
}

/**
 * The OS user whose global scope a Harnesses page shows. The choice lives in the page URL
 * (?scope_user=) and goes to the backend as a header, so no page has to pass it on.
 * Only /harnesses pages send it; the backend ignores it elsewhere.
 */
export function scopeUserHeaders(): Record<string, string> {
  if (typeof window === 'undefined' || !window.location.pathname.startsWith('/harnesses')) return {}
  const user = new URLSearchParams(window.location.search).get('scope_user')
  return user ? { 'X-Harness-Scope-User': user } : {}
}

/**
 * Build an API endpoint URL with optional query parameters.
 * Filters out undefined values automatically.
 */
export function buildEndpoint(
  endpoint: string,
  params?: Record<string, string | number | boolean | undefined>
): string {
  if (!params) return endpoint;

  const searchParams = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined) {
      searchParams.append(key, String(value));
    }
  });

  const queryString = searchParams.toString();
  return queryString ? `${endpoint}?${queryString}` : endpoint;
}

interface StructuredApiErrorDetail {
  message?: string
  block_code?: string
  code?: string
  msg?: string
  proven_non_write?: boolean
  [key: string]: unknown
}

export interface ApiError {
  message?: string
  detail?: string | StructuredApiErrorDetail | Array<{ msg?: string }>
  /** The failed Supervisor launch step (#2564), next to the `detail` code older pages read. */
  failure_code?: string
}

const operatorErrorMessages: Record<string, string> = {
  setup_admin_session_required: 'Sign in as an admin to set up a repository.',
  setup_busy: 'A setup is running. Wait for it to finish.',
  setup_not_found: 'This setup is unavailable.',
  setup_plan_changed: 'The setup plan changed. Preview it again.',
  setup_proposal_not_found: 'This proposal expired, was replaced, or is no longer available.',
  setup_proposal_decided: 'This proposal already has a decision. Check its current state.',
  setup_request_invalid: 'The setup request is invalid. Ask the Supervisor for a new proposal.',
  setup_accept_failed: 'Setup could not record acceptance. Check its state and preview again.',
  setup_preflight_blocked: 'Setup has a blocked or unknown check. Preview it again.',
  setup_preflight_failed: 'Setup checks could not finish. Preview the setup again.',
  setup_sqlite_required: 'Configure the factory to use SQLite before setup.',
  setup_facts_unknown: 'Setup facts are incomplete. Preview the setup again.',
  setup_provenance_unknown: 'Setup history is unknown. Review it before setup.',
  setup_supervisor_unknown: 'The Supervisor state is unknown. Review it before setup.',
  setup_supervisor_unready: 'Open the Supervisor terminal. Check its screen and preview setup again.',
  setup_tmux_unavailable: 'Check the tmux installation before setup.',
  setup_dedicated_unsupported: 'Use Add a repository in the factory instead.',
  setup_checkout_changed: 'The checkout changed. Preview the setup again.',
  setup_repository_changed: 'The repository or base branch changed. Preview the setup again.',
  setup_labels_changed: 'The repository labels changed. Preview the setup again.',
  setup_offline: 'Run setup on the online factory.',
  setup_prepare_failed: 'Preparation could not finish. Check the checkout and preview again.',
  setup_factory_supervisor_present: 'Remove inherited Supervisor coverage before setup.',
  setup_inherited_supervisor: 'Remove inherited Supervisor coverage before setup.',
  setup_provenance_changed: 'Setup history changed. Preview the setup again.',
  setup_provenance_conflict: 'Setup history conflicts with the current records. Review it before setup.',
  setup_team_conflict: 'The team conflicts with the approved plan. Review the team and preview again.',
  setup_scope_conflict: 'The repository scope conflicts with the approved plan. Review the scope and preview again.',
  setup_other_supervisor: 'The team has another Supervisor. Review its binding before setup.',
  team_has_other_supervisor: 'The team has another Supervisor. Review its binding before setup.',
  setup_team_step_failed: 'The team setup step could not finish. Preview the setup again.',
  setup_owner_changed: 'The approving admin session or owner changed. Sign in and preview again.',
  setup_codex_trust_required: 'Review the Codex folder trust and Supervisor permission mode.',
  setup_supervisor_changed: 'The Supervisor changed. Preview the setup again.',
  setup_supervisor_mode_changed: 'The Supervisor permission mode changed. Preview the setup again.',
  setup_supervisor_worktree_changed: 'The Supervisor worktree changed. Preview the setup again.',
  setup_supervisor_provenance_failed: 'The Supervisor record could not be verified. Review setup history.',
  setup_supervisor_starting: 'The Supervisor is starting. Review its state before setup.',
  setup_supervisor_stopping: 'The Supervisor is stopping. Review its state before setup.',
  setup_supervisor_lost: 'The Supervisor session is lost. Review its state before setup.',
  setup_supervisor_uncertain: 'The Supervisor state is uncertain. Review its state before setup.',
  setup_supervisor_failed: 'The Supervisor step could not finish. Review its state before setup.',
  setup_supervisor_trust_failed: "Folder trust could not be prepared. Check the factory account's native configuration and preview again.",
  setup_supervisor_trust_pending: 'Open the Supervisor terminal and answer the trust question. Preview setup again.',
  setup_supervisor_other_team: 'The Supervisor already serves another team. Ask it to propose this repository. Approve on the Supervisor page or in synth.',
  setup_run_failed: 'Setup stopped. Review its state and preview again.',
  operator_token_required: 'Enter the Director key to continue.',
  operator_token_invalid: 'The Director key was rejected. Clear it and enter a valid key.',
  operator_token_unconfigured: 'The Director key is not configured on the backend.',
  own_ready_label_is_not_of_another_factory: 'Your own ready label is not a label of another factory.',
  signin_required: 'Sign in to continue.',
  signin_not_configured: 'Sign-in is unavailable on this factory.',
  signin_misconfigured: 'GitHub sign-in is misconfigured on this factory.',
  github_state_invalid: 'This sign-in is no longer valid. Start again.',
  github_code_invalid: 'GitHub rejected the sign-in code. Start again.',
  github_unavailable: 'GitHub sign-in is temporarily unavailable.',
  expired_token: 'The GitHub device code expired. Start again.',
  access_denied: 'GitHub device sign-in was denied.',
  slow_down: 'Wait before checking GitHub sign-in again.',
  too_many_signin_attempts: 'Too many device sign-in attempts. Try again later.',
  remember_browser_only: 'Only a browser can stay signed in.',
  local_code_invalid: 'This code does not work. It may be used, expired or replaced by a newer one. Run synth-city sign-in again.',
  local_signin_requires_local_request: "Local sign-in works only on the factory's own computer, at localhost, or through an SSH tunnel.",
  local_session_requires_local_request: "This session works only on the factory's own computer. Sign in again.",
  user_session_invalid: 'Your session has ended. Sign in again.',
  user_session_not_found: 'That session could not be found.',
  user_session_revoke_forbidden: 'You can only end your own sessions.',
  supervisor_pane_fenced: 'This target is unavailable through the legacy terminal.',
  supervisor_model_incompatible: 'That model uses a different launch configuration.',
  supervisor_actor_not_bound: 'This Supervisor is not bound to the target team.',
  supervisor_actor_unowned: 'Assign this Supervisor to a user before binding it.',
  supervisor_owner_not_team_director: 'The Supervisor’s owner must be a Director of this team.',
  actor_owned_by_other_user: 'This Supervisor already has a different owner.',
  actor_bound_to_other_users_team: 'The selected user must direct every team this Supervisor serves.',
  browser_actor_not_assignable: 'A browser Agent Mail actor cannot be assigned as a Supervisor.',
  external_actor_send_forbidden: 'This Agent Mail credential cannot send to that destination.',
  maintainer_not_found: 'That maintainer could not be found.',
  installation_checks_unknown: 'The checks could not finish. Check again in a moment.',
  recovery_merge_scope_disabled: 'Enable this repository scope before using recovery merge.',
  recovery_merge_human_policy_supervisor: 'A team Director must perform this recovery merge.',
  scope_identity_in_use: 'This repo has active work. Finish it before you change its identity or base ref, or remove it. After a rename on GitHub, its new name is accepted while issues only wait, if nothing else changes and GitHub confirms that it is the same repository.',
}

const userPolicyMessages: Record<string, string> = {
  admin_required: 'Only an admin can do this.',
  not_team_director: 'Only a Director of this team can do this.',
  user_exists: 'A user with that GitHub login already exists.',
  last_admin: 'The factory must have at least one admin.',
  bootstrap_user_fixed: 'The bootstrap admin cannot be demoted or removed.',
  last_team_director: 'Each team must have at least one Director.',
  supervisor_binding_changed: 'The Supervisor binding changed. Refresh and try again.',
  maintainer_already_registered: 'This factory already has a maintainer. End it before you register another one.',
  maintainer_ended: 'This maintainer has ended. Refresh and try again.',
}

export function apiErrorMessage(error: ApiError, fallback = 'An error occurred'): string {
  if (typeof error.detail === 'string') return operatorErrorMessages[error.detail] ?? error.detail
  if (Array.isArray(error.detail)) {
    const messages = error.detail.map((item) => item.msg).filter(Boolean)
    if (messages.length > 0) return messages.join(', ')
  }
  if (error.detail && !Array.isArray(error.detail) && typeof error.detail === 'object') {
    if (error.detail.message) return error.detail.message
    if (error.detail.msg) return error.detail.msg
    const code = error.detail.code
    if (code && Object.hasOwn(userPolicyMessages, code)) return userPolicyMessages[code]
  }
  return error.message || fallback
}

export class ApiHttpError extends Error {
  readonly status: number
  readonly blockCode?: string
  readonly code?: string
  readonly provenNonWrite?: boolean
  /** A plain string `detail`, such as `not_admitted`: the refusal code itself, before it becomes a message. */
  readonly detailCode?: string
  readonly detail?: ApiError['detail']
  readonly failureCode?: string

  constructor(
    message: string, status: number, blockCode?: string, code?: string, provenNonWrite?: boolean,
    detailCode?: string, detail?: ApiError['detail'], failureCode?: string,
  ) {
    super(message)
    this.name = 'ApiHttpError'
    this.status = status
    this.blockCode = blockCode
    this.code = code
    this.provenNonWrite = provenNonWrite
    this.detailCode = detailCode
    this.detail = detail
    this.failureCode = failureCode
  }
}

/**
 * Whether an error shows that the stored Director key itself was refused (#2089, R1): the request sent the key, and
 * the answer is 401 operator_token_invalid. A refused session (user_session_invalid) or a refused terminal ticket is
 * not a refused key, so only this outcome may clear the stored key.
 */
export function keyWasRefused(error: unknown, sent: DirectorCredential | null | undefined): boolean {
  return sent?.kind === 'key' && error instanceof ApiHttpError && error.status === 401
    && error.detailCode === 'operator_token_invalid'
}

function httpError(response: Response, body: ApiError): ApiHttpError {
  const detail = body.detail
  const structured = detail && !Array.isArray(detail) && typeof detail === 'object' ? detail : undefined
  return new ApiHttpError(
    apiErrorMessage(body), response.status, structured?.block_code, structured?.code, structured?.proven_non_write,
    typeof detail === 'string' ? detail : undefined, detail,
    typeof body.failure_code === 'string' ? body.failure_code : undefined,
  )
}

/**
 * The error for a failed response, read the one way every request reads it: the JSON body, else the status line. A
 * string detail is kept as detailCode, so keyWasRefused sees it on every path, the allow-listed raw fetches too.
 */
export async function errorFromResponse(response: Response): Promise<ApiHttpError> {
  const body: ApiError = await response.json().catch(() => ({
    message: `HTTP ${response.status}: ${response.statusText}`,
  }))
  return httpError(response, body)
}

export class ApiClient {
  private async request<T>(
    endpoint: string,
    options?: RequestInit
  ): Promise<T> {
    return apiClient<T>(endpoint, options)
  }

  async get<T>(endpoint: string): Promise<T> {
    return this.request<T>(endpoint, { method: 'GET' })
  }

  async post<T>(endpoint: string, data?: unknown): Promise<T> {
    return this.request<T>(endpoint, {
      method: 'POST',
      body: JSON.stringify(data),
    })
  }

  async put<T>(endpoint: string, data?: unknown): Promise<T> {
    return this.request<T>(endpoint, {
      method: 'PUT',
      body: JSON.stringify(data),
    })
  }

  async delete<T>(endpoint: string): Promise<T> {
    return this.request<T>(endpoint, { method: 'DELETE' })
  }
}

export const api = new ApiClient()

/** The error body of a response, read from a copy so the caller can still read it; null when it cannot be read. */
async function peekError(response: Response): Promise<ApiError | null> {
  try {
    return await response.clone().json()
  } catch {
    return null
  }
}

/**
 * How a request with a credential is sent (#2672), in a header or in a sign-in's body: to the configured controller only,
 * also after a redirect, which would take the credential with it. A controller on the page's own origin may redirect
 * within that origin. One on another origin (VITE_API_URL) may not redirect at all: the browser cannot check where it
 * would go.
 */
export const CONTROLLER_ONLY: Pick<RequestInit, 'mode' | 'redirect'> =
  new URL(API_BASE_URL, window.location.href).origin === window.location.origin ? { mode: 'same-origin' } : { redirect: 'error' }

/**
 * One request with this tab's credential, shared by apiClient and apiFetch so both behave the same (#2202): the
 * session, or the key only when no session is stored; and, on a 401 that needs sign-in, the session cleared and
 * SIGNIN_REQUIRED_EVENT sent.
 */
async function sendWithCredentials(endpoint: string, options?: RequestInit): Promise<Response> {
  // No request starts while this tab signs out (#2202): not with the old session, and not without one.
  if (signingOut) throw new SignedOutError()
  assertMaySend()
  const work = sendOnce(endpoint, options, sessionGeneration)
  inFlight.add(work)
  try {
    return await work
  } finally {
    inFlight.delete(work)
  }
}

async function sendOnce(endpoint: string, options: RequestInit | undefined, generation: number): Promise<Response> {
  // A request sent before a sign-out began belongs to an ended session: its answer no longer acts on this tab's
  // credentials (no clearing, no sign-in redirect), whenever it arrives.
  const ended = () => generation !== sessionGeneration
  assertBrowserNativeRequest(endpoint, options?.method ?? 'GET')
  const url = `${API_BASE_URL}${endpoint}`
  const sent = mergeHeaders({
    ...(options?.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
    ...storedCredentialHeaders(),
    ...scopeUserHeaders(),
  }, options?.headers)
  // The one-credential rule, checked on what would be sent (R1): never both the session and the key.
  if (carriesBothCredentials(sent)) throw new CredentialConflictError()
  const response = await fetch(url, { ...options, headers: sent, ...CONTROLLER_ONLY })
  const carried = sentCredential(sent)
  if (response.status === 401) {
    const body = await peekError(response)
    // R4: only for the credential this request carried, while this tab still holds it (none for none), and only once
    // until the next sign-in. A newer sign-in is never cleared or redirected by an older request's answer.
    if (typeof body?.detail === 'string' && SIGNIN_REQUIRED_CODES.has(body.detail) && !ended() && stillStored(carried)
      && !signinRedirectSent) {
      signinRedirectSent = true
      await clearUserSession()
      window.dispatchEvent(new Event(SIGNIN_REQUIRED_EVENT))
    }
  } else if (response.status === 403) {
    // R4: a refusal may mean the permissions changed; the error itself reaches the caller as before.
    if (!ended()) window.dispatchEvent(new Event(PERMISSIONS_REFRESH_EVENT))
  } else if (response.ok && carried !== null && stillStored(carried)) {
    signinRedirectSent = false
  }
  return response
}

// #2202: signing out. The order is guaranteed here, in the one request path, not by when React unmounts a page.
/** A request refused because this tab is signing out. It never reached the network. */
export class SignedOutError extends Error {
  constructor() {
    super('Signing out.')
    this.name = 'SignedOutError'
  }
}
/** #2643: a page that is blocked or about to load again sends nothing. For the requests outside this file too, right before they go. */
export function assertMaySend(): void {
  if (!maySend()) throw new SignedOutError()
}
/** Sent on this window when a sign-out starts and when it ends. */
export const SIGNING_OUT_EVENT = 'synth-city:signing-out'
const SIGNOUT_WAIT_MS = 5_000
const REVOKE_RETRY_MS = 1_000
const REVOKE_TIMEOUT_MS = 5_000
let signingOut = false
let sessionGeneration = 0
const inFlight = new Set<Promise<Response>>()

export function isSigningOut(): boolean {
  return signingOut
}

/** Whether a sign-out is what stops the requests, and not a page that is about to load again. */
export function signOutRunning(): boolean {
  return signingOut && !isStopped()
}

/** No request starts any more, and no late answer counts: this page is about to be loaded again (#2643). */
export function stopSending(): void {
  signingOut = true
  stopPage()
  sessionGeneration++
  window.dispatchEvent(new Event(SIGNING_OUT_EVENT))
}

/** Only for tests: forget requests an earlier test left pending, and any sign-out it left running. */
export function resetRequestTracking(): void {
  inFlight.clear()
  signins.clear()
  signingOut = false
  signinRedirectSent = false
}

/** POST /auth/sign-out with the session being ended. It is the one request a sign-out sends past its own barrier. */
export function revokeSession(session: string, signal?: AbortSignal, init?: RequestInit): Promise<Response> {
  return fetch(`${API_BASE_URL}auth/sign-out`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...credentialHeaders({ kind: 'session', token: session }) },
    signal,
    ...init,
    ...CONTROLLER_ONLY,
  })
}

/** The same for every session of this person, and their browser Mail and terminals. `endSession` takes it as its `revoke`. */
export function revokeEverywhere(session: string, signal: AbortSignal): Promise<Response> {
  return fetch(`${API_BASE_URL}auth/sign-out-everywhere`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', ...credentialHeaders({ kind: 'session', token: session }) }, signal,
    ...CONTROLLER_ONLY,
  })
}

/** One revoke try, given five seconds. A try that has not answered by then is cancelled and counts as a network failure;
 * whatever it answers later is never read, so it cannot change the barrier, the stored session or a later session. */
async function revokeAttempt(revoke: (session: string, signal: AbortSignal) => Promise<Response>, session: string): Promise<Response> {
  const controller = new AbortController()
  const sent = revoke(session, controller.signal)
  let timer: ReturnType<typeof setTimeout> | undefined
  const deadline = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => {
      controller.abort()
      reject(new DOMException('The sign-out request did not answer in time.', 'TimeoutError'))
    }, REVOKE_TIMEOUT_MS)
  })
  try {
    return await Promise.race([sent, deadline])
  } finally {
    clearTimeout(timer)
  }
}

/** What became of a sign-out. 'refused': any final answer but a 2xx. 'unreachable': no answer in time, no network, or a 5xx. */
export type SignOutOutcome = 'ended' | 'refused' | 'unreachable'

/**
 * End this tab's session. (1) No request starts from now until the end. (2) The stored session is cleared at once and
 * never restored. (3) Requests already sent are waited for, at most five seconds, so none is answered after the
 * revocation; one still pending then is answered as an ended session's request (see sendOnce). So is the removal of a
 * remembered session, which all tabs lose: within the same five seconds, or this page is blocked. (4) The session is
 * revoked: an answer of 2xx, or 401 (it had already ended), or another 4xx is final; a network error, a 5xx or a try
 * that does not answer within five seconds is tried once more after a second. When both tries fail, the tab is still
 * signed out and the server ends the session at its own limit. (5) Whatever happens, requests may start again at the
 * end: a sign-out takes at most 5 + 5 + 1 + 5 = 16 seconds. Answers what the last try of (4) came to, or null when there was
 * no session to end.
 */
export async function endSession(revoke: (session: string, signal: AbortSignal) => Promise<Response> = revokeSession, everywhere = false): Promise<SignOutOutcome | null> {
  cancelRemember()
  const session = getUserSession() ?? sessionToRevoke()
  if (!session) return null
  signingOut = true
  sessionGeneration++
  window.dispatchEvent(new Event(SIGNING_OUT_EVENT))
  const cleared = clearUserSession()
  try {
    let waited: ReturnType<typeof setTimeout> | undefined
    await Promise.race([
      Promise.allSettled([...inFlight]),
      new Promise<void>((resolve) => { waited = setTimeout(resolve, SIGNOUT_WAIT_MS) }),
    ])
    clearTimeout(waited)
    await cleared
    let outcome: SignOutOutcome = 'unreachable'
    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        const response = await revokeAttempt(revoke, session)
        // Not a 401: it can also mean that only this request was refused.
        outcome = response.ok ? 'ended' : response.status < 500 ? 'refused' : 'unreachable'
        if (response.status < 500) break
      } catch { /* The network failed, or the try did not answer in time: try once more. */ }
      if (attempt === 1) await new Promise((resolve) => setTimeout(resolve, REVOKE_RETRY_MS))
    }
    sessionAnswered(session, outcome === 'ended', everywhere)
    return outcome
  } finally {
    signingOut = false
    window.dispatchEvent(new Event(SIGNING_OUT_EVENT))
  }
}

/** The file name a download response gives (Content-Disposition), or the fallback. */
function downloadName(disposition: string | null, fallback: string): string {
  const encoded = disposition?.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
  if (encoded) {
    try {
      return decodeURIComponent(encoded)
    } catch {
      return fallback
    }
  }
  return disposition?.match(/filename="?([^";]+)"?/i)?.[1] ?? fallback
}

/**
 * #2202: download a file through the same credentialed request as every other read (a plain link would carry no
 * credential, so with sign-in on it would be refused), and save it from a blob under the server's file name.
 */
const DOWNLOAD_REVOKE_DELAY_MS = 60_000

export async function apiDownload(endpoint: string, fallbackName: string): Promise<void> {
  const response = await apiFetch(endpoint)
  if (!response.ok) {
    const error: ApiError = (await peekError(response)) ?? { message: `HTTP ${response.status}` }
    throw new Error(apiErrorMessage(error, 'The download failed'))
  }
  const url = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = downloadName(response.headers.get('Content-Disposition'), fallbackName)
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  // #2286: Safari reads the blob after the click returns, so the URL is revoked only after a generous delay.
  setTimeout(() => URL.revokeObjectURL(url), DOWNLOAD_REVOKE_DELAY_MS)
}

/** The raw Response of an API request made with this tab's credential, for a caller that reads a status or a blob. */
export function apiFetch(endpoint: string, options?: RequestInit): Promise<Response> {
  return sendWithCredentials(endpoint, options)
}

/**
 * A sign-in request (#2642). It carries no stored credential and is never repeated with one: the controller refuses a key
 * it does not know on open routes too, so an old key would lock the person out of signing in. As in sendOnce, an answer to
 * a sign-in from before a sign-out no longer acts on this tab.
 */
export function anonymousApiClient<T>(endpoint: string, options?: Pick<RequestInit, 'method' | 'body'>): Promise<T> {
  const sent = sendAnonymously<T>(endpoint, options)
  if (!endpoint.endsWith('/complete')) return sent
  const signin = sent.finally(() => signins.delete(signin))
  signins.add(signin)
  return signin
}

/** The sign-ins that the factory has not answered yet. The answer brings a session that nobody else can end. */
const signins = new Set<Promise<unknown>>()
const SIGNIN_WAIT_MS = 5_000

/** Go to another page, but first let a running sign-in answer, so that its unused session is ended. At most five seconds. */
export function afterSignins(go: () => void): void {
  if (signins.size === 0) { go(); return }
  const late = new Promise((resolve) => { setTimeout(resolve, SIGNIN_WAIT_MS) })
  void Promise.race([Promise.allSettled(signins), late]).then(go)
}

async function sendAnonymously<T>(endpoint: string, options?: Pick<RequestInit, 'method' | 'body'>): Promise<T> {
  if (signingOut) throw new SignedOutError()
  assertMaySend()
  const generation = sessionGeneration
  const response = await fetch(`${API_BASE_URL}${endpoint}`, { ...options, headers: { 'Content-Type': 'application/json' }, ...CONTROLLER_ONLY })
  if (!response.ok) throw await errorFromResponse(response)
  const answer = await response.json()
  if (!maySend() || (options?.method === 'POST' && generation !== sessionGeneration)) {
    discardSession(answer?.session_token)
    throw new SignedOutError()
  }
  return answer
}

/**
 * End a new session that this tab will not use, also while the page loads again. `again`: it was for all tabs and has no idle
 * limit, so a page that stays tries once more when the factory did not answer or failed.
 */
export function discardSession(session: unknown, again = false): void {
  if (typeof session !== 'string') return
  void revokeSession(session, undefined, { keepalive: true }).then(({ status }) => status >= 500, () => true).then((failed) => {
    if (failed && again) setTimeout(() => { if (!isStopped()) discardSession(session) }, REVOKE_RETRY_MS)
  })
}

export async function apiClient<T>(endpoint: string, options?: RequestInit): Promise<T> {
  try {
    const response = await sendWithCredentials(endpoint, options)

    if (response.ok) notifyApiWrite(options?.method, endpoint)

    // Handle 204 No Content responses
    if (response.status === 204) {
      return {} as T
    }

    if (!response.ok) {
      throw await errorFromResponse(response)
    }

    return response.json()
  } catch (error) {
    if (error instanceof Error) {
      throw error
    }
    throw new Error('An unknown error occurred', { cause: error })
  }
}
