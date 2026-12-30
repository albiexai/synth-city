import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { completeLocalSignin, fetchAuthStatus } from '../src/features/auth/api'
import { apiClient, apiFetch, resetRequestTracking, revokeEverywhere, revokeSession, setUserSession } from '../src/lib/api'
import { clearUserSession } from '../src/lib/authHeaders'

// SI-D5 (#2672): a held credential goes on every request, to this controller only. Synthetic values.
const KEY = 'synthetic-key'
const SESSION = 'synthetic-session'

type Sent = { url: string; method: string; mode?: RequestMode; redirect?: RequestRedirect; keepalive?: boolean; signal?: AbortSignal | null; key: string | null; session: string | null }
let sent: Sent[] = []

beforeEach(() => {
  resetRequestTracking()
  sent = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const headers = new Headers(init.headers)
    sent.push({ url, method: init.method ?? 'GET', mode: init.mode, redirect: init.redirect, keepalive: init.keepalive, signal: init.signal, key: headers.get('X-Synth-City-Operator-Token'), session: headers.get('X-Synth-City-User-Session') })
    return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })
  }))
})
afterEach(async () => { clearOperatorToken(); await clearUserSession(); vi.unstubAllGlobals(); vi.unstubAllEnvs() })

describe('the credential on a request', () => { // invariant
  it('sends the stored key on reads and writes, and lets no redirect take it to another origin', async () => {
    setOperatorToken(KEY)
    await apiClient('factory/work-items')
    await apiClient('config/files', { method: 'PUT', body: '{}' })
    await apiFetch('backup/1/download')
    expect(sent.map(({ method, key, mode }) => [method, key, mode])).toEqual(
      [['GET', KEY, 'same-origin'], ['PUT', KEY, 'same-origin'], ['GET', KEY, 'same-origin']])
  })

  it('sends the stored session, never the key beside it, on reads and on both sign-outs', async () => {
    setOperatorToken(KEY)
    setUserSession(SESSION)
    const { signal } = new AbortController()
    await apiClient('factory/work-items')
    await revokeSession(SESSION, signal, { keepalive: true })
    await revokeEverywhere(SESSION, signal)
    const own = { session: SESSION, key: null, mode: 'same-origin' }
    expect(sent).toMatchObject([own, { ...own, keepalive: true, signal }, { ...own, signal }])
  })

  it('follows no redirect of a controller that VITE_API_URL puts on another origin', async () => {
    vi.stubEnv('VITE_API_URL', 'https://controller.example.test/api/v1/')
    vi.resetModules()
    const elsewhere = await import('../src/lib/api')
    const itsKey = await import('../src/features/agent-teams/operatorAuth')
    itsKey.setOperatorToken(KEY)
    await elsewhere.apiClient('factory/work-items')
    expect(sent).toMatchObject([{ url: 'https://controller.example.test/api/v1/factory/work-items', key: KEY, redirect: 'error' }])
    expect(sent[0].mode).toBeUndefined()
  })

  it('keeps the status read and the sign-in calls anonymous', async () => {
    setOperatorToken(KEY)
    await fetchAuthStatus()
    await completeLocalSignin('synthetic-code')
    // The sign-in's body carries its one-time code, so it too goes to this controller only.
    expect(sent.map(({ key, session, mode }) => [key, session, mode])).toEqual([[null, null, 'same-origin'], [null, null, 'same-origin']])
  })

  it('sends nothing when nothing is stored', async () => {
    await apiClient('factory/work-items')
    expect(sent).toMatchObject([{ key: null, session: null }])
  })
})
