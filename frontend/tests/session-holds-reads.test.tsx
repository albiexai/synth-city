import { act, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ProjectProvider } from '../src/contexts/ProjectContext'
import { ProviderProvider } from '../src/contexts/ProviderContext'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { refreshCredentials, resetAuthState, useSessionGate } from '../src/features/auth/useSession'
import { resetRequestTracking, setSigninEnabled, signedIn } from '../src/lib/api'
import { clearUserSession, setUserSession } from '../src/lib/authHeaders'
import { jsonResponse } from './helpers/factory'

// The providers wait for sign-in status when no credential is held. Projects also needs admin read access.
function SessionGate() {
  useSessionGate()
  return null
}

const READS = ['projects', 'agent-teams/presets', 'providers']
let sent: string[] = []
type Answer = { status?: number; body?: unknown } | Promise<{ status?: number; body?: unknown }>

function identity(role: 'admin' | 'member'): Answer {
  return { body: { user_id: 1, github_login: 'fixture', display_name: 'Fixture',
    role, credential: 'session', directed_preset_ids: [], github_avatar_url: null } }
}

function fakeFetch(statusAnswer: () => Answer, meAnswer: () => Answer = () => identity('admin')) {
  sent = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), 'http://fixture.test').pathname.replace(/^\/api\/v1\//, '')
    sent.push(path)
    if (path === 'auth/status' || path === 'auth/me') {
      const { status = 200, body = {} } = await (path === 'auth/status' ? statusAnswer() : meAnswer())
      return jsonResponse(body, status)
    }
    return jsonResponse(path === 'projects' ? { projects: [] } : path === 'agent-teams/presets' ? { presets: [] } : { providers: [] })
  }))
}
const status = (signin_enabled: boolean) => () => ({ body: { signin_enabled, device_flow_enabled: false } })
const reads = () => sent.filter((path) => READS.includes(path)).sort()
const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 30)) })
const renderProviders = () => render(<MemoryRouter><SessionGate /><ProjectProvider><ProviderProvider><p>page</p></ProviderProvider></ProjectProvider></MemoryRouter>)

beforeEach(() => {
  resetRequestTracking()
  setSigninEnabled(null)
  clearUserSession()
  clearOperatorToken()
  resetAuthState()
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  setSigninEnabled(null)
  clearUserSession()
  clearOperatorToken()
  resetAuthState()
})

describe('the app-wide reads and the first /auth/status', () => {
  it.each([
    ['sign-in is on', status(true), false],
    ['sign-in is off', status(false), true],
    ['the status read fails', () => ({ status: 503 }), true],
    ['the status reply is malformed', () => ({ body: { signin_enabled: 'yes' } }), true],
  ])('with no credential, when %s', async (_name, answer, runs) => {
    fakeFetch(answer)
    renderProviders()
    await settle()
    expect(sent.filter((path) => path === 'auth/status')).toHaveLength(1)
    expect(reads()).toEqual(runs ? [...READS].sort() : [])
  })

  it.each([
    ['a session', () => setUserSession('sess-1')],
    ['the key', () => setOperatorToken('key-1')],
  ])('with sign-in on and %s held, the reads run', async (_name, hold) => {
    hold()
    fakeFetch(status(true))
    renderProviders()
    await settle()
    expect(reads()).toEqual([...READS].sort())
  })

  it.each(['admin', 'member'] as const)('waits for the session role before reading projects (%s)', async (role) => {
    let finishIdentity!: () => void
    const pendingIdentity = new Promise<void>((resolve) => { finishIdentity = resolve })
    setUserSession('sess-1')
    fakeFetch(status(true), async () => { await pendingIdentity; return identity(role) })
    renderProviders()
    await settle()
    expect(sent).toContain('auth/me')
    expect(reads()).toEqual(['agent-teams/presets', 'providers'])
    finishIdentity()
    await settle()
    expect(reads()).toEqual(role === 'admin' ? [...READS].sort() : ['agent-teams/presets', 'providers'])
  })

  it.each([
    ['fails', { status: 503, body: { detail: 'fixture unavailable' } }],
    ['is malformed', { body: { role: 'member', directed_preset_ids: 'unknown' } }],
  ])('reads projects when the completed session identity %s', async (_name, answer) => {
    let finishIdentity!: (response: Awaited<Answer>) => void
    const pendingIdentity = new Promise<Awaited<Answer>>((resolve) => { finishIdentity = resolve })
    setUserSession('sess-1')
    fakeFetch(status(true), () => pendingIdentity)
    renderProviders()
    await settle()
    expect(sent).toContain('auth/me')
    expect(reads()).toEqual(['agent-teams/presets', 'providers'])
    finishIdentity(answer)
    await settle()
    expect(reads()).toEqual([...READS].sort())
  })

  it('holds a new session’s projects read while its own role is pending after an earlier identity failure', async () => {
    let finishNext!: () => void
    const nextIdentity = new Promise<void>((resolve) => { finishNext = resolve })
    const me = vi.fn<() => Answer>()
      .mockReturnValueOnce({ status: 503, body: { detail: 'fixture unavailable' } })
      .mockImplementation(async () => { await nextIdentity; return identity('member') })
    setUserSession('sess-1')
    fakeFetch(status(true), me)
    const first = renderProviders()
    await settle()
    expect(reads()).toContain('projects')
    first.unmount()

    sent = []
    signedIn('sess-2')
    refreshCredentials()
    renderProviders()
    await settle()
    expect(sent).toContain('auth/me')
    expect(reads()).not.toContain('projects')
    finishNext()
    await settle()
    expect(reads()).not.toContain('projects')
  })

  it('no read starts before the first status ends, and with sign-in off they start when it does', async () => {
    let answer!: () => void
    const pending = new Promise<{ body: unknown }>((resolve) => { answer = () => resolve({ body: { signin_enabled: false, device_flow_enabled: false } }) })
    fakeFetch(() => pending)
    renderProviders()
    await settle()
    expect(sent).toEqual(['auth/status'])
    answer()
    await settle()
    expect(reads()).toEqual([...READS].sort())
  })

  it('holds again at sign-out, and the providers poll stops', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    fakeFetch(status(true))
    renderProviders()
    await settle()
    expect(reads()).toEqual([])
    await act(async () => { signedIn('sess-1'); refreshCredentials() })
    await settle()
    expect(reads()).toEqual([...READS].sort())
    await act(async () => { clearUserSession(); refreshCredentials() })
    await settle()
    sent = []
    await act(async () => { vi.advanceTimersByTime(61_000) })
    expect(reads()).toEqual([])
  })
})
