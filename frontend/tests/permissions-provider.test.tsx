import { act, render, renderHook, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import type { UserIdentity } from '../src/features/auth/types'
import {
  type Holder, type Permissions, PermissionsProvider, useDirectorCredential, usePermissions,
} from '../src/features/auth/usePermissions'
import { refreshCredentials, resetAuthState, useSessionGate } from '../src/features/auth/useSession'
import {
  apiClient, notifyApiWrite, PERMISSIONS_REFRESH_EVENT, resetRequestTracking, setSigninEnabled, signedIn,
} from '../src/lib/api'
import { clearUserSession, getUserSession as getUserSessionNow, setUserSession } from '../src/lib/authHeaders'

// #2220 (S3-b1b-3, step 3 plan R2, R3 and R5): the permissions provider, with fetch faked. It gates nothing; these cases
// pin what canAct and whyNot answer in each mode, and when the permissions are read again.

type Sent = { path: string; headers: Record<string, string> }
let sent: Sent[] = []
const keyHeader = 'x-synth-city-operator-token'
const sessionHeader = 'x-synth-city-user-session'

type Answer = { status?: number; body?: unknown } | Promise<{ status?: number; body?: unknown }>
/** fetch answers /auth/status and /auth/me from these (the identity answer sees the request headers); anything else from `other`. */
function fakeFetch(
  statusAnswer: () => Answer,
  meAnswer: (headers: Record<string, string>) => Answer = () => ({ status: 404 }),
  other: () => Answer = () => ({}),
) {
  sent = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const path = new URL(String(input), 'http://fixture.test').pathname.replace(/^\/api\/v1\//, '')
    sent.push({ path, headers: Object.fromEntries(new Headers(init.headers).entries()) })
    const headers = sent[sent.length - 1].headers
    const { status = 200, body = {} } = await (path === 'auth/status' ? statusAnswer() : path === 'auth/me' ? meAnswer(headers) : other())
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  }))
}

const on = () => ({ body: { signin_enabled: true, device_flow_enabled: false } })
const off = () => ({ body: { signin_enabled: false, device_flow_enabled: false } })
const identity = (role: 'admin' | 'member', directed: number[] | 'all', credential: UserIdentity['credential'] = 'session') =>
  () => ({ body: { user_id: 1, github_login: 'octo', display_name: 'Octo', role, credential, directed_preset_ids: directed, github_avatar_url: null } })
const meReads = () => sent.filter((request) => request.path === 'auth/me')
const statusReads = () => sent.filter((request) => request.path === 'auth/status')
const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 30)) })
/** A promise and its resolver, to hold an answer until the test lets it go. */
function held<T>() {
  let release!: (value: T) => void
  const promise = new Promise<T>((resolve) => { release = resolve })
  return { promise, release }
}

let current: Permissions
function Probe({ seen }: { seen: (permissions: Permissions) => void }) {
  useSessionGate()
  seen(usePermissions())
  return null
}
function renderProvider() {
  const seen = (permissions: Permissions) => { current = permissions }
  return render(<MemoryRouter><PermissionsProvider><Probe seen={seen} /></PermissionsProvider></MemoryRouter>)
}
const allHolders: [Holder, number | undefined][] = [
  ['admin', undefined], ['settings', undefined], ['any_user', undefined], ['team_director', undefined], ['team_director', 7],
]
const allAllowed = () => allHolders.every(([holder, presetId]) => current.canAct(holder, presetId))

beforeEach(() => {
  resetRequestTracking()
  setSigninEnabled(null)
  clearUserSession()
  clearOperatorToken()
  resetAuthState()
})
afterEach(() => {
  vi.unstubAllGlobals()
  setSigninEnabled(null)
  clearUserSession()
  clearOperatorToken()
  resetAuthState()
})

describe('modes and the R3 defaults', () => {
  it('with sign-in off every holder is allowed and /auth/me is never read', async () => {
    fakeFetch(off)
    renderProvider()
    await waitFor(() => expect(sent.some((request) => request.path === 'auth/status')).toBe(true))
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)) })
    expect(current.mode).toBe('signin_off')
    expect(allAllowed()).toBe(true)
    expect(current.whyNot('settings')).toBeNull()
    expect(meReads()).toHaveLength(0)
  })

  it('while the status is still loading everything is enabled', async () => {
    setUserSession('sess-1')
    fakeFetch(() => new Promise(() => undefined))
    renderProvider()
    expect(allAllowed()).toBe(true)
  })

  it('when the status read fails everything is enabled', async () => {
    setUserSession('sess-1')
    fakeFetch(() => ({ status: 503 }))
    renderProvider()
    await waitFor(() => expect(sent.some((request) => request.path === 'auth/status')).toBe(true))
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)) })
    expect(allAllowed()).toBe(true)
  })

  it.each([
    ['fails', () => ({ status: 500 })],
    ['is unparseable', () => ({ body: { user_id: 1, role: 'owner', directed_preset_ids: 'some' } })],
  ])('with a session whose /auth/me %s, everything is enabled', async (_name, me) => {
    setUserSession('sess-1')
    fakeFetch(on, me)
    renderProvider()
    await waitFor(() => expect(meReads()).toHaveLength(1))
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)) })
    expect(current.mode).toBe('session')
    expect(allAllowed()).toBe(true)
  })

  it('signed out, every holder is refused and the reason is to sign in', async () => {
    fakeFetch(on)
    renderProvider()
    await waitFor(() => expect(current.mode).toBe('signed_out'))
    expect(allHolders.some(([holder, presetId]) => current.canAct(holder, presetId))).toBe(false)
    expect(current.whyNot('any_user')).toBe('Sign in to do this.')
  })
})

describe('R5 holder rules with a session', () => {
  it('an admin may act as admin, settings and any user, as a Director of a directed team, and with no team given', async () => {
    setUserSession('sess-1')
    fakeFetch(on, identity('admin', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('admin'))
    expect(current.canAct('admin')).toBe(true)
    expect(current.canAct('settings')).toBe(true)
    expect(current.canAct('any_user')).toBe(true)
    expect(current.canAct('team_director')).toBe(true)
    expect(current.canAct('team_director', 7)).toBe(true)
    expect(current.canAct('team_director', 8)).toBe(false)
    expect(current.whyNot('team_director', 8)).toBe('Only a Director of this team can do this.')
  })

  it('a member may act as any user and as a Director of a directed team only', async () => {
    setUserSession('sess-1')
    fakeFetch(on, identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    expect(current.canAct('any_user')).toBe(true)
    expect(current.canAct('team_director', 7)).toBe(true)
    expect(current.canAct('admin')).toBe(false)
    expect(current.whyNot('admin')).toBe('Only an admin can do this.')
    expect(current.canAct('settings')).toBe(false)
    expect(current.whyNot('settings')).toBe('Only an admin can do this.')
    // With no team given, team_director means admins only (R5).
    expect(current.canAct('team_director')).toBe(false)
    expect(current.whyNot('team_director')).toBe('Only an admin can do this.')
  })

  it('settings stays admin-only for a member, even with a team they direct (V2 review 1036)', async () => {
    setUserSession('sess-1')
    fakeFetch(on, identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    expect(current.canAct('settings', 7)).toBe(false)
    expect(current.whyNot('settings', 7)).toBe('Only an admin can do this.')
  })

  it('directed_preset_ids that are not whole numbers count as unknown, so everything is enabled (V2 review 1036)', async () => {
    setUserSession('sess-1')
    fakeFetch(on, identity('member', ['1'] as unknown as number[]))
    renderProvider()
    await waitFor(() => expect(meReads()).toHaveLength(1))
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)) })
    expect(current.mode).toBe('session')
    expect(allAllowed()).toBe(true)
  })

  it('directed_preset_ids "all" counts as a Director of every team', async () => {
    setUserSession('sess-1')
    fakeFetch(on, identity('member', 'all'))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    expect(current.canAct('team_director', 42)).toBe(true)
  })
})

describe('the emergency key', () => {
  it('reads /auth/me once with the key alone, and allows every holder', async () => {
    setOperatorToken('emergency-key')
    fakeFetch(on, identity('admin', 'all', 'emergency_key'))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('admin'))
    expect(current.mode).toBe('emergency_key')
    expect(meReads()).toHaveLength(1)
    expect(meReads()[0].headers[keyHeader]).toBe('emergency-key')
    expect(meReads()[0].headers[sessionHeader]).toBeUndefined()
    expect(allAllowed()).toBe(true)
  })
})

describe('a member identity kept after the session ends (V2 review 1036)', () => {
  it('with the emergency key held, every holder is allowed', async () => {
    setUserSession('sess-1')
    setOperatorToken('emergency-key')
    fakeFetch(on, identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    // The session ends while the key stays; the identity read before is kept until it is read again.
    clearUserSession()
    act(() => { setOperatorToken('emergency-key') })
    await waitFor(() => expect(current.mode).toBe('emergency_key'))
    expect(allAllowed()).toBe(true)
  })

  it('when sign-in turns off, every holder is allowed', async () => {
    setUserSession('sess-1')
    setOperatorToken('emergency-key')
    let signinOn = true
    fakeFetch(() => (signinOn ? on() : off()), identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    signinOn = false
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    await waitFor(() => expect(current.mode).toBe('signin_off'))
    expect(allAllowed()).toBe(true)
  })

  it('with only the key held, the identity is kept when the stored credentials are read again', async () => {
    setOperatorToken('emergency-key')
    fakeFetch(on, identity('admin', 'all', 'emergency_key'))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('admin'))
    act(() => { setOperatorToken('emergency-key') })
    expect(current.role).toBe('admin')
    expect(meReads()).toHaveLength(1)
  })
})

describe('the permissions are read again', () => {
  async function signedInMember() {
    setUserSession('sess-1')
    fakeFetch(on, identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(meReads()).toHaveLength(1))
  }

  it('on window focus', async () => {
    await signedInMember()
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    await waitFor(() => expect(meReads()).toHaveLength(2))
  })

  it('on a 403 (PERMISSIONS_REFRESH_EVENT)', async () => {
    await signedInMember()
    await act(async () => { window.dispatchEvent(new Event(PERMISSIONS_REFRESH_EVENT)) })
    await waitFor(() => expect(meReads()).toHaveLength(2))
  })

  it.each(['users/3', 'agent-teams/presets/7/directors'])('after a write to %s', async (endpoint) => {
    await signedInMember()
    await act(async () => { notifyApiWrite('POST', endpoint) })
    await waitFor(() => expect(meReads()).toHaveLength(2))
  })

  it('on window focus with only the emergency key held (V2 review 1036)', async () => {
    setOperatorToken('emergency-key')
    fakeFetch(on, identity('admin', 'all', 'emergency_key'))
    renderProvider()
    await waitFor(() => expect(meReads()).toHaveLength(1))
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    await waitFor(() => expect(meReads()).toHaveLength(2))
    expect(meReads()[1].headers[keyHeader]).toBe('emergency-key')
  })

  it('not after an unrelated write', async () => {
    await signedInMember()
    await act(async () => { notifyApiWrite('POST', 'agent-teams/presets/7') })
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
    expect(meReads()).toHaveLength(1)
  })
})

describe('a refresh that is pending, failed or malformed counts as unknown (V1 review 1038)', () => {
  async function knownMember(statusAnswer: () => Answer) {
    setUserSession('sess-1')
    fakeFetch(statusAnswer, identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    expect(current.canAct('admin')).toBe(false)
  }

  it('while a refresh is pending, the old identity no longer restricts anything', async () => {
    let next: Promise<{ body: unknown }> | null = null
    await knownMember(() => next ?? on())
    const pending = held<{ body: unknown }>()
    next = pending.promise
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    expect(current.canAct('admin')).toBe(true)
    pending.release(on())
    await waitFor(() => expect(current.canAct('admin')).toBe(false))
  })

  it('after a failed refresh, the old identity no longer restricts anything', async () => {
    let fail = false
    await knownMember(() => (fail ? { status: 503 } : on()))
    fail = true
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    await settle()
    expect(statusReads()).toHaveLength(2)
    expect(current.canAct('admin')).toBe(true)
  })

  it('a malformed status clears nothing and leaves the permissions unknown', async () => {
    let malformed = false
    await knownMember(() => (malformed ? { body: { signin_enabled: 'no', device_flow_enabled: false } } : on()))
    malformed = true
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    await settle()
    expect(getUserSessionNow()).toBe('sess-1')
    expect(current.canAct('admin')).toBe(true)
  })
})

describe('only the current permission result is published (V1 review 1038)', () => {
  it('an identity read for a replaced session is dropped; the new session\'s identity wins', async () => {
    const oldAnswer = held<{ body: unknown }>()
    const newAnswer = held<{ body: unknown }>()
    setUserSession('sess-1')
    fakeFetch(on, (headers) => (headers[sessionHeader] === 'sess-1' ? oldAnswer.promise : newAnswer.promise))
    renderProvider()
    await waitFor(() => expect(meReads()).toHaveLength(1))
    // A newer sign-in replaces the session while the older identity read is still out.
    setUserSession('sess-2')
    act(() => { refreshCredentials() })
    oldAnswer.release(identity('member', [])())
    await waitFor(() => expect(meReads()).toHaveLength(2))
    // The older answer was never published: the identity stays unknown until the new session's read answers.
    expect(current.role).toBeNull()
    expect(current.canAct('admin')).toBe(true)
    newAnswer.release(identity('admin', [7])())
    await waitFor(() => expect(current.role).toBe('admin'))
    await settle()
    expect(current.role).toBe('admin')
    expect(meReads().map((request) => request.headers[sessionHeader])).toEqual(['sess-1', 'sess-2'])
  })

  it('replacing a session whose identity has loaded makes it unknown until the new read answers (V2 review 1039)', async () => {
    const newAnswer = held<{ body: unknown }>()
    setUserSession('sess-a')
    fakeFetch(on, (headers) => (headers[sessionHeader] === 'sess-a' ? identity('member', [7])() : newAnswer.promise))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    expect(current.canAct('admin')).toBe(false)
    signedIn('sess-b')
    act(() => { refreshCredentials() })
    expect(current.role).toBeNull()
    expect(allAllowed()).toBe(true)
    newAnswer.release(identity('admin', [7])())
    await waitFor(() => expect(current.role).toBe('admin'))
  })

  it('a status reply read for a replaced session is discarded before it can clear the newer one (V1 review 1041)', async () => {
    let next: Promise<{ body: unknown }> | null = null
    setUserSession('sess-a')
    fakeFetch(() => next ?? on(), identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    const pending = held<{ body: unknown }>()
    next = pending.promise
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    // A newer sign-in completes while the status read is still out; that read then answers "sign-in off".
    signedIn('sess-b')
    act(() => { refreshCredentials() })
    next = null
    pending.release(off())
    await waitFor(() => expect(statusReads()).toHaveLength(3))
    expect(getUserSessionNow()).toBe('sess-b')
  })

  it('with no credential change in flight, a sign-in-off status still drops the old session', async () => {
    let signinOn = true
    setUserSession('sess-a')
    fakeFetch(() => (signinOn ? on() : off()), identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    signinOn = false
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    await waitFor(() => expect(current.mode).toBe('signin_off'))
    expect(getUserSessionNow()).toBeNull()
  })

  it('replacing the key with another key reads the identity again for the new key', async () => {
    setOperatorToken('key-1')
    fakeFetch(on, identity('admin', 'all', 'emergency_key'))
    renderProvider()
    await waitFor(() => expect(meReads()).toHaveLength(1))
    act(() => { setOperatorToken('key-2') })
    await waitFor(() => expect(meReads()).toHaveLength(2))
    expect(meReads()[1].headers[keyHeader]).toBe('key-2')
  })
})

describe('a refresh never repeats its own 403 (V1 review 1038)', () => {
  it('a 403 on the refresh\'s own identity read ends after that round', async () => {
    setUserSession('sess-1')
    fakeFetch(on, () => ({ status: 403, body: { detail: { code: 'admin_required' } } }))
    renderProvider()
    await waitFor(() => expect(meReads()).toHaveLength(1))
    await settle()
    expect(meReads()).toHaveLength(1)
    expect(current.canAct('admin')).toBe(true)
  })

  it('a 403 on the refresh\'s own status read ends after that round (V2 review 1039)', async () => {
    setUserSession('sess-1')
    fakeFetch(() => ({ status: 403, body: { detail: { code: 'admin_required' } } }), identity('member', [7]))
    renderProvider()
    await waitFor(() => expect(statusReads()).toHaveLength(1))
    await settle()
    expect(statusReads()).toHaveLength(1)
    expect(allAllowed()).toBe(true)
  })

  it('an unrelated 403 during a refresh is still answered by one more refresh', async () => {
    let next: Promise<{ body: unknown }> | null = null
    setUserSession('sess-1')
    fakeFetch(() => next ?? on(), identity('member', [7]), () => ({ status: 403, body: { detail: { code: 'not_team_director' } } }))
    renderProvider()
    await waitFor(() => expect(current.role).toBe('member'))
    expect(statusReads()).toHaveLength(1)
    const pending = held<{ body: unknown }>()
    next = pending.promise
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    // Another page's request is refused while the refresh is still reading the status.
    await act(async () => { await apiClient('agent-teams/presets/7', { method: 'PATCH', body: '{}' }).catch(() => undefined) })
    next = null
    pending.release(on())
    await waitFor(() => expect(statusReads()).toHaveLength(3))
    await settle()
    expect(statusReads()).toHaveLength(3)
  })
})

describe('useDirectorCredential', () => {
  it('gives the session first, then the key, then none, and follows a key stored later', () => {
    const { result } = renderHook(() => useDirectorCredential())
    expect(result.current).toBeNull()
    act(() => { setOperatorToken('key-1') })
    expect(result.current).toEqual({ kind: 'key', token: 'key-1' })
    setUserSession('sess-1')
    act(() => { setOperatorToken('key-2') })
    expect(result.current).toEqual({ kind: 'session', token: 'sess-1' })
  })
})
