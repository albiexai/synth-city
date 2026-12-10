import { assertBrowserNativeRequest } from '@/features/native-settings/surfaceRegistry'
import { getOperatorToken } from '@/features/agent-teams/operatorAuth'
import { PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'
import { API_BASE_URL } from './constants'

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

// Codebase audit 2026-11-30 (WS-3 CRIT-1): these reads return the content of a file the caller names, so the backend
// asks for the Director key on them too when one is configured.
const FILE_CONTENT_READS = ['config/raw', 'codex-config/file', 'codex-config/raw', 'memory/file', 'memory/imports', 'installation/checks', 'installation/settings']

function isFileContentRead(endpoint?: string): boolean {
  if (!endpoint) return false
  const path = endpoint.replace(/^\/+/, '').replace(/^api\/v1\//, '').split('?')[0]
  return FILE_CONTENT_READS.includes(path)
}

/**
 * The stored Director key for a write request, so settings writes pass the backend's guard when a key is
 * configured. Reads carry it only for the file-content reads above.
 */
export function operatorWriteHeaders(method = 'GET', endpoint?: string): Record<string, string> {
  if (READ_METHODS.has(method.toUpperCase()) && !isFileContentRead(endpoint)) return {}
  const token = getOperatorToken()
  return token ? { 'X-Synth-City-Operator-Token': token } : {}
}

// #2088 (S2-d1): a signed-in person's session. Like the Director key it lives in this tab's sessionStorage only.
const USER_SESSION_KEY = PRODUCT_STORAGE_KEYS.userSession
const USER_SESSION_HEADER = 'X-Synth-City-User-Session'
const OPERATOR_TOKEN_HEADER = 'x-synth-city-operator-token'
/** Sent on this window when a request needs sign-in: the session (if any) has already been cleared. */
export const SIGNIN_REQUIRED_EVENT = 'synth-city:signin-required'
const SIGNIN_REQUIRED_CODES = new Set(['signin_required', 'user_session_invalid'])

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

// Whether this factory has sign-in on, from /auth/status: null until it is known. Until then requests go as with
// sign-in off.
let signinEnabled: boolean | null = null
export function setSigninEnabled(enabled: boolean | null): void {
  signinEnabled = enabled
}

/**
 * The one credential a request carries. A stored session goes on every request; the Director key then never does,
 * so a request never carries both. With sign-in on, a person who chose the emergency key sends it on every request,
 * because reads need a credential too. With sign-in off the key goes exactly as before sign-in existed.
 */
export function credentialHeaders(method = 'GET', endpoint?: string): Record<string, string> {
  const session = getUserSession()
  if (session) return { [USER_SESSION_HEADER]: session }
  const key = signinEnabled ? getOperatorToken() : null
  return key ? { 'X-Synth-City-Operator-Token': key } : operatorWriteHeaders(method, endpoint)
}

/** A caller's own headers, without a Director key while a session is stored (the session is the credential). */
function callerHeaders(headers: HeadersInit | undefined): HeadersInit | undefined {
  if (!headers || !getUserSession()) return headers
  const kept = new Headers(headers)
  kept.delete(OPERATOR_TOKEN_HEADER)
  return Object.fromEntries(kept.entries())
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

export interface ApiError {
  message?: string
  detail?: string | { message?: string; block_code?: string; code?: string; msg?: string; proven_non_write?: boolean } | Array<{ msg?: string }>
}

const operatorErrorMessages: Record<string, string> = {
  operator_token_required: 'Enter the Director key to continue.',
  operator_token_invalid: 'The Director key was rejected. Clear it and enter a valid key.',
  operator_token_unconfigured: 'The Director key is not configured on the backend.',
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
  user_session_invalid: 'Your session has ended. Sign in again.',
  user_session_not_found: 'That session could not be found.',
  user_session_revoke_forbidden: 'You can only end your own sessions.',
  supervisor_actor_not_bound: 'This Supervisor is not bound to the target team.',
  external_actor_send_forbidden: 'This Agent Mail credential cannot send to that destination.',
  installation_checks_unknown: 'The checks could not finish. Check again in a moment.',
  scope_identity_in_use: 'This repo has active work. Change its identity or base ref only after that work is finished.',
}

const userPolicyMessages: Record<string, string> = {
  user_exists: 'A user with that GitHub login already exists.',
  last_admin: 'The factory must have at least one admin.',
  bootstrap_user_fixed: 'The bootstrap admin cannot be demoted or removed.',
  last_team_director: 'Each team must have at least one Director.',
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

  constructor(message: string, status: number, blockCode?: string, code?: string, provenNonWrite?: boolean, detailCode?: string) {
    super(message)
    this.name = 'ApiHttpError'
    this.status = status
    this.blockCode = blockCode
    this.code = code
    this.provenNonWrite = provenNonWrite
    this.detailCode = detailCode
  }
}

function httpError(response: Response, body: ApiError): ApiHttpError {
  const detail = body.detail
  const blockCode = detail && !Array.isArray(detail) && typeof detail === 'object'
    ? detail.block_code
    : undefined
  return new ApiHttpError(apiErrorMessage(body), response.status, blockCode, detail && !Array.isArray(detail) && typeof detail === 'object' ? detail.code : undefined,
    detail && !Array.isArray(detail) && typeof detail === 'object' ? detail.proven_non_write : undefined,
    typeof detail === 'string' ? detail : undefined)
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

// Helper function for simpler API calls
// #2088: headers that are a credential of their own; a request that sent one is never retried with the key.
const CREDENTIAL_HEADERS = ['x-synth-city-user-session', 'x-synth-city-operator-token', 'x-synth-city-session-token',
  'x-synth-city-terminal-token', 'authorization']
const KEY_RETRY_METHODS = new Set(['GET', 'HEAD'])

/** The error body of a response, read from a copy so the caller can still read it; null when it cannot be read. */
async function peekError(response: Response): Promise<ApiError | null> {
  try {
    return await response.clone().json()
  } catch {
    return null
  }
}

/**
 * A read sent before /auth/status said sign-in is on carries no key, so a factory with sign-in on refuses it with
 * 401 signin_required although the person chose the emergency key. Such a read is a candidate for one retry with the
 * key: a GET or HEAD (the backend's read gate refuses it before any handler runs) that sent no credential and was
 * refused with signin_required. Whether it is retried is decided by the state at the retry site (see apiClient).
 */
async function signinRequiredRead(response: Response, method: string, sent: Record<string, string>): Promise<boolean> {
  if (response.status !== 401 || !KEY_RETRY_METHODS.has(method)) return false
  const names = new Set(Object.keys(sent).map((name) => name.toLowerCase()))
  if (CREDENTIAL_HEADERS.some((name) => names.has(name))) return false
  const body = await peekError(response)
  return body?.detail === 'signin_required'
}

/**
 * One request with this tab's credential, shared by apiClient and apiFetch so both behave the same (#2202): the
 * session, or the key only when no session is stored; the one stored-key retry of a read sent before sign-in was known
 * (#2205); and, on a final 401 that needs sign-in, the session cleared and SIGNIN_REQUIRED_EVENT sent.
 */
async function sendWithCredentials(endpoint: string, options?: RequestInit): Promise<Response> {
  // No request starts while this tab signs out (#2202): not with the old session, and not without one.
  if (signingOut) throw new SignedOutError()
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
  // credentials (no stored-key retry, no clearing, no sign-in redirect), whenever it arrives.
  const ended = () => generation !== sessionGeneration
  assertBrowserNativeRequest(endpoint, options?.method ?? 'GET')
  const url = `${API_BASE_URL}${endpoint}`
  const method = (options?.method ?? 'GET').toUpperCase()
  const sent = {
    'Content-Type': 'application/json',
    ...credentialHeaders(options?.method, endpoint),
      ...scopeUserHeaders(),
    ...callerHeaders(options?.headers),
  } as Record<string, string>
  let response = await fetch(url, { ...options, headers: sent })
  const candidate = await signinRequiredRead(response, method, sent)
  // The state now, after the first read and its body (V1, #2205): a status that turned out off, a session stored
  // meanwhile, or a key forgotten meanwhile each cancel the retry. Nothing is awaited between this check and the send.
  const key = candidate && signinEnabled !== false && getUserSession() === null ? getOperatorToken() : null
  // At most one retry: a single second call, never a loop. It repeats the first request's own headers (its scope
  // user too, even if the page has moved since), which carried no credential, and adds the key alone.
  if (key !== null && !ended()) {
    if (signinEnabled === null) setSigninEnabled(true)
    response = await fetch(url, { ...options, headers: { ...sent, 'X-Synth-City-Operator-Token': key } })
  }
  if (response.status === 401) {
    const body = await peekError(response)
    if (typeof body?.detail === 'string' && SIGNIN_REQUIRED_CODES.has(body.detail) && !ended()) {
      clearUserSession()
      window.dispatchEvent(new Event(SIGNIN_REQUIRED_EVENT))
    }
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

/** Only for tests: forget requests an earlier test left pending, and any sign-out it left running. */
export function resetRequestTracking(): void {
  inFlight.clear()
  signingOut = false
}

/** POST /auth/sign-out with the session being ended. It is the one request a sign-out sends past its own barrier. */
export function revokeSession(session: string, signal?: AbortSignal): Promise<Response> {
  return fetch(`${API_BASE_URL}auth/sign-out`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', [USER_SESSION_HEADER]: session },
    signal,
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

/**
 * End this tab's session. (1) No request starts from now until the end. (2) The stored session is cleared at once and
 * never restored. (3) Requests already sent are waited for, at most five seconds, so none is answered after the
 * revocation; one still pending then is answered as an ended session's request (see sendOnce). (4) The session is
 * revoked: an answer of 2xx, or 401 (it had already ended), or another 4xx is final; a network error, a 5xx or a try
 * that does not answer within five seconds is tried once more after a second. When both tries fail, the tab is still
 * signed out and the server ends the session at its idle limit. (5) Whatever happens, requests may start again at the
 * end: a sign-out takes at most 5 + 5 + 1 + 5 = 16 seconds.
 */
export async function endSession(revoke: (session: string, signal: AbortSignal) => Promise<Response> = revokeSession): Promise<void> {
  const session = getUserSession()
  if (session === null) return
  signingOut = true
  sessionGeneration++
  window.dispatchEvent(new Event(SIGNING_OUT_EVENT))
  clearUserSession()
  try {
    let waited: ReturnType<typeof setTimeout> | undefined
    await Promise.race([
      Promise.allSettled([...inFlight]),
      new Promise<void>((resolve) => { waited = setTimeout(resolve, SIGNOUT_WAIT_MS) }),
    ])
    clearTimeout(waited)
    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        const response = await revokeAttempt(revoke, session)
        if (response.status < 500) return
      } catch { /* The network failed, or the try did not answer in time: try once more. */ }
      if (attempt === 1) await new Promise((resolve) => setTimeout(resolve, REVOKE_RETRY_MS))
    }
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
  // Revoked once the click has handed the blob to the download.
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

/** The raw Response of an API request made with this tab's credential, for a caller that reads a status or a blob. */
export function apiFetch(endpoint: string, options?: RequestInit): Promise<Response> {
  return sendWithCredentials(endpoint, options)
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
      const error: ApiError = await response.json().catch(() => ({
        message: `HTTP ${response.status}: ${response.statusText}`,
      }))
      throw httpError(response, error)
    }

    return response.json()
  } catch (error) {
    if (error instanceof Error) {
      throw error
    }
    throw new Error('An unknown error occurred', { cause: error })
  }
}
