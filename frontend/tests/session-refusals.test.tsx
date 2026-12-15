import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import {
  ApiHttpError, apiClient, apiFetch, endSession, PERMISSIONS_REFRESH_EVENT, resetRequestTracking, setSigninEnabled, signedIn,
  SIGNIN_REQUIRED_EVENT,
} from '../src/lib/api'
import { clearUserSession, getUserSession, setUserSession } from '../src/lib/authHeaders'

// #2214 (S3-b1b-2, step 3 plan R4): central handling of 401 and 403. A sign-in-required 401 acts only for the session
// the request carried while this tab still holds it, and redirects once until the next sign-in; a 403 asks whoever
// holds the permissions to read them again and still reaches the caller. fetch is faked; nothing reaches a network.

type Answer = { status: number; detail?: string }
const sessionHeader = 'x-synth-city-user-session'

/** fetch answers each request from `answer`, given that request's session header; each answer can be held back. */
function fakeFetch(answer: (session: string | null) => Answer | Promise<Answer>) {
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit = {}) => {
    const session = new Headers(init.headers).get(sessionHeader)
    const { status, detail } = await answer(session)
    return new Response(status === 204 ? null : JSON.stringify(detail ? { detail } : {}), {
      status, headers: { 'Content-Type': 'application/json' },
    })
  }))
}

/** A promise and its resolver, to hold a request's answer until the test lets it go. */
function held<T>() {
  let release!: (value: T) => void
  const promise = new Promise<T>((resolve) => { release = resolve })
  return { promise, release }
}

let signinEvents = 0
let refreshEvents = 0
const onSignin = () => { signinEvents++ }
const onRefresh = () => { refreshEvents++ }

beforeEach(() => {
  resetRequestTracking()
  setSigninEnabled(true)
  clearUserSession()
  clearOperatorToken()
  signinEvents = 0
  refreshEvents = 0
  window.addEventListener(SIGNIN_REQUIRED_EVENT, onSignin)
  window.addEventListener(PERMISSIONS_REFRESH_EVENT, onRefresh)
})
afterEach(() => {
  window.removeEventListener(SIGNIN_REQUIRED_EVENT, onSignin)
  window.removeEventListener(PERMISSIONS_REFRESH_EVENT, onRefresh)
  vi.unstubAllGlobals()
  setSigninEnabled(null)
  clearUserSession()
  clearOperatorToken()
})

const refusal = (request: Promise<unknown>) => request.then(() => null, (error: unknown) => error)

describe('a refused session signs this tab out once (R4)', () => {
  it('test_invalid_session_signs_out_once: two refusals of one session clear it and redirect once', async () => {
    signedIn('sess-1')
    fakeFetch(() => ({ status: 401, detail: 'user_session_invalid' }))
    const [first, second] = await Promise.all([refusal(apiClient('projects')), refusal(apiClient('providers'))])
    expect(first).toBeInstanceOf(ApiHttpError)
    expect(second).toBeInstanceOf(ApiHttpError)
    expect(getUserSession()).toBeNull()
    expect(signinEvents).toBe(1)
    // A read sent after the sign-out, with no credential, is refused too, but the tab is already on its way to sign in.
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
  })

  it('a success of the refused session that arrives late does not allow a second redirect', async () => {
    signedIn('sess-1')
    const late = held<Answer>()
    let calls = 0
    fakeFetch(() => calls++ === 0 ? late.promise : { status: 401, detail: 'user_session_invalid' })
    const slow = apiClient('providers')
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
    // The earlier request, sent with the session that has since been refused, now succeeds.
    late.release({ status: 200 })
    await slow
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
  })

  it('a success that carried no credential does not allow a second redirect (V2 review 1029)', async () => {
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
    // An answer that proves nothing about a sign-in, such as the anonymous status read.
    fakeFetch(() => ({ status: 200 }))
    await apiClient('auth/status')
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
  })

  it('a success with a key this tab no longer holds does not allow a second redirect (V2 review 1029)', async () => {
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
    setOperatorToken('key-1')
    const late = held<Answer>()
    fakeFetch(() => late.promise)
    const slow = apiClient('projects')
    // The stored key is replaced before the answer for key-1 arrives.
    setOperatorToken('key-2')
    late.release({ status: 200 })
    await slow
    clearOperatorToken()
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
  })

  it('a new sign-in allows the next redirect', async () => {
    signedIn('sess-1')
    fakeFetch(() => ({ status: 401, detail: 'user_session_invalid' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
    signedIn('sess-2')
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(2)
    expect(getUserSession()).toBeNull()
  })

  it('a person who goes on with the emergency key is redirected again once that key no longer works', async () => {
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(1)
    // The emergency key works: a request with the key this tab still holds succeeds.
    setOperatorToken('emergency-key')
    fakeFetch(() => ({ status: 200 }))
    await apiClient('projects')
    // The key is later forgotten, and the next read needs sign-in again.
    clearOperatorToken()
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    await refusal(apiClient('projects'))
    expect(signinEvents).toBe(2)
  })
})

describe('an older request never undoes a newer sign-in (R4 token equality)', () => {
  it('a refusal of an earlier session that arrives after a newer sign-in keeps the newer session', async () => {
    signedIn('sess-old')
    const answer = held<Answer>()
    fakeFetch((session) => session === 'sess-old' ? answer.promise : { status: 200 })
    const older = refusal(apiClient('projects'))
    // A newer sign-in completes while the older request is still waiting for its answer.
    signedIn('sess-new')
    answer.release({ status: 401, detail: 'user_session_invalid' })
    expect(await older).toBeInstanceOf(ApiHttpError)
    expect(getUserSession()).toBe('sess-new')
    expect(signinEvents).toBe(0)
  })

  it('a refusal of a request sent with no session leaves a session stored since alone', async () => {
    const answer = held<Answer>()
    fakeFetch((session) => session === null ? answer.promise : { status: 200 })
    const older = refusal(apiClient('projects'))
    signedIn('sess-new')
    answer.release({ status: 401, detail: 'signin_required' })
    await older
    expect(getUserSession()).toBe('sess-new')
    expect(signinEvents).toBe(0)
  })

  it.each(['POST', 'DELETE'])('an older %s refused after a newer sign-in keeps the newer session and the redirect state (V1 review 1033)', async (method) => {
    signedIn('sess-old')
    const answer = held<Answer>()
    fakeFetch((session) => session === 'sess-old' ? answer.promise : { status: 401, detail: 'user_session_invalid' })
    const older = refusal(apiClient('projects/1', { method, body: method === 'POST' ? '{}' : undefined }))
    signedIn('sess-new')
    answer.release({ status: 401, detail: 'user_session_invalid' })
    const error = await older
    // The refusal reaches the caller that sent the write, and nothing else changes.
    expect(error).toBeInstanceOf(ApiHttpError)
    expect((error as ApiHttpError).status).toBe(401)
    expect(getUserSession()).toBe('sess-new')
    expect(signinEvents).toBe(0)
    // The redirect was not used up: a refusal of the newer session still sends this tab to sign in, once.
    await refusal(apiClient('projects'))
    expect(getUserSession()).toBeNull()
    expect(signinEvents).toBe(1)
  })

  it('a late refusal of a request that carried nothing leaves a tab now using the emergency key alone (V1 review 1033)', async () => {
    // A write: a read refused this way is retried once with the stored key (#2205), so the key itself answers it.
    const answer = held<Answer>()
    fakeFetch(() => answer.promise)
    const older = refusal(apiClient('projects', { method: 'POST', body: '{}' }))
    // The person signs in with the emergency key before the earlier credential-free read is answered.
    setOperatorToken('emergency-key')
    answer.release({ status: 401, detail: 'signin_required' })
    expect(await older).toBeInstanceOf(ApiHttpError)
    expect(signinEvents).toBe(0)
  })

  it('with nothing held, a refusal of a request that carried nothing redirects to sign in', async () => {
    fakeFetch(() => ({ status: 401, detail: 'signin_required' }))
    expect(await refusal(apiClient('projects'))).toBeInstanceOf(ApiHttpError)
    expect(signinEvents).toBe(1)
  })

  it('a refusal of the session this tab still holds clears it and redirects', async () => {
    setUserSession('sess-1')
    fakeFetch(() => ({ status: 401, detail: 'user_session_invalid' }))
    await refusal(apiClient('projects'))
    expect(getUserSession()).toBeNull()
    expect(signinEvents).toBe(1)
  })
})

describe('a 403 asks for the permissions to be read again and still reaches the caller (R4)', () => {
  it.each([
    ['apiClient, a read', () => apiClient('projects')],
    ['apiClient, a write', () => apiClient('projects', { method: 'POST', body: '{}' })],
  ])('%s', async (_name, call) => {
    signedIn('sess-1')
    fakeFetch(() => ({ status: 403, detail: 'not_team_director' }))
    const error = await refusal(call())
    expect(error).toBeInstanceOf(ApiHttpError)
    expect((error as ApiHttpError).status).toBe(403)
    expect(refreshEvents).toBe(1)
    expect(getUserSession()).toBe('sess-1')
    expect(signinEvents).toBe(0)
  })

  it('explains a refused Supervisor terminal target without ending the user session', async () => {
    signedIn('sess-1')
    fakeFetch(() => ({ status: 403, detail: 'supervisor_pane_fenced' }))
    const error = await refusal(apiClient('agent-bridge/token'))
    expect((error as ApiHttpError).message).toBe('This target is unavailable through the legacy terminal.')
    expect(getUserSession()).toBe('sess-1')
  })

  it('apiFetch returns the 403 response, and the refresh is asked for', async () => {
    signedIn('sess-1')
    fakeFetch(() => ({ status: 403, detail: 'admin_required' }))
    const response = await apiFetch('users', { method: 'DELETE' })
    expect(response.status).toBe(403)
    expect(refreshEvents).toBe(1)
  })

  it('a 403 answering a request from a session that has since signed out asks for nothing', async () => {
    signedIn('sess-1')
    const answer = held<Answer>()
    fakeFetch((session) => session === 'sess-1' ? answer.promise : { status: 200 })
    const older = refusal(apiClient('projects'))
    const signingOut = endSession(async () => new Response(null, { status: 204 }))
    answer.release({ status: 403, detail: 'not_team_director' })
    await older
    await signingOut
    expect(refreshEvents).toBe(0)
  })
})
