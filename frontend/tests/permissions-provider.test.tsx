import { act, render, renderHook, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import type { UserIdentity } from '../src/features/auth/types'
import {
  type Holder, type Permissions, PermissionsProvider, useDirectorCredential, usePermissions,
} from '../src/features/auth/usePermissions'
import { resetAuthState, useSessionGate } from '../src/features/auth/useSession'
import {
  notifyApiWrite, PERMISSIONS_REFRESH_EVENT, resetRequestTracking, setSigninEnabled,
} from '../src/lib/api'
import { clearUserSession, setUserSession } from '../src/lib/authHeaders'

// #2220 (S3-b1b-3, step 3 plan R2, R3 and R5): the permissions provider, with fetch faked. It gates nothing; these cases
// pin what canAct and whyNot answer in each mode, and when the permissions are read again.

type Sent = { path: string; headers: Record<string, string> }
let sent: Sent[] = []
const keyHeader = 'x-synth-city-operator-token'
const sessionHeader = 'x-synth-city-user-session'

type Answer = { status?: number; body?: unknown } | Promise<{ status?: number; body?: unknown }>
/** fetch answers /auth/status and /auth/me from these; anything else is an empty 200. */
function fakeFetch(statusAnswer: () => Answer, meAnswer: () => Answer = () => ({ status: 404 })) {
  sent = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const path = new URL(String(input), 'http://fixture.test').pathname.replace(/^\/api\/v1\//, '')
    sent.push({ path, headers: Object.fromEntries(new Headers(init.headers).entries()) })
    const { status = 200, body = {} } = await (path === 'auth/status' ? statusAnswer() : path === 'auth/me' ? meAnswer() : {})
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  }))
}

const on = () => ({ body: { signin_enabled: true, device_flow_enabled: false } })
const off = () => ({ body: { signin_enabled: false, device_flow_enabled: false } })
const identity = (role: 'admin' | 'member', directed: number[] | 'all', credential: UserIdentity['credential'] = 'session') =>
  () => ({ body: { user_id: 1, github_login: 'octo', display_name: 'Octo', role, credential, directed_preset_ids: directed, github_avatar_url: null } })
const meReads = () => sent.filter((request) => request.path === 'auth/me')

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
