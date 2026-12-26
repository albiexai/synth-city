import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useEffect } from 'react'
import userEvent from '@testing-library/user-event'
import { BrowserRouter, MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AuthCallbackPage } from '../src/features/auth/AuthCallbackPage'
import { SessionHeader } from '../src/features/auth/SessionHeader'
import { PermissionsProvider } from '../src/features/auth/usePermissions'
import { UsersPage } from '../src/features/users/UsersPage'
import { SignInPage } from '../src/features/auth/SignInPage'
import { base64url, challengeOf, fetchAuthStatus, sameOriginPath } from '../src/features/auth/api'
import { resetAuthState, useSessionGate } from '../src/features/auth/useSession'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { subscribeRecent } from '../src/components/layout/recentPages'
import { PRODUCT_STORAGE_KEYS } from '../src/lib/browserStorageMigration'
import { apiClient, CredentialConflictError, endSession, getUserSession, isSigningOut, resetRequestTracking, revokeSession, SignedOutError, SIGNING_OUT_EVENT, setSigninEnabled, setUserSession } from '../src/lib/api'

// #2088 (S2-d1): the web sign-in UI. GitHub and the backend are faked at fetch; nothing here reaches a network.

type Answer = { status?: number; body?: unknown } | Promise<never>
type Call = { path: string; method: string; headers: Record<string, string>; body: unknown }

let calls: Call[] = []
function fakeBackend(answers: Record<string, Answer | ((call: Call) => Answer)>) {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const path = url.replace(/^\/api\/v1\//, '').split('?')[0]
    const call: Call = {
      path, method: (init.method ?? 'GET').toUpperCase(),
      headers: Object.fromEntries(new Headers(init.headers).entries()),
      body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
    }
    calls.push(call)
    const answer = typeof answers[path] === 'function' ? (answers[path] as (call: Call) => Answer)(call) : answers[path]
    if (answer instanceof Promise) return answer
    const { status = 200, body = {} } = answer ?? { status: 404, body: { detail: 'not_found' } }
    return new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  }))
}

const ON = { body: { signin_enabled: true, device_flow_enabled: false } }
const OFF = { body: { signin_enabled: false, device_flow_enabled: false } }
const ME = { user_id: 7, github_login: 'mpatel', display_name: 'M Patel', role: 'member', credential: 'session', directed_preset_ids: [], github_avatar_url: null }
const pending = 'synthCitySigninPending'

function Where({ onVisit }: { onVisit?: (path: string) => void } = {}) {
  const location = useLocation()
  useEffect(() => { onVisit?.(`${location.pathname}${location.search}`) }, [location, onVisit])
  return <output data-testid="where">{`${location.pathname}${location.search}`}</output>
}
function Gate() { useSessionGate(); return null }
const where = () => screen.getByTestId('where').textContent
const keyField = () => screen.getByLabelText(/^Director key/, { selector: 'input' })

/** A state as the server signs it: base64url(nonce|challenge|expires) and a signature the browser never checks. */
const signedState = (nonce: string, challenge: string) =>
  `${base64url(new TextEncoder().encode(`${nonce}|${challenge}|4102444800`))}.${'s'.repeat(43)}`

async function startedSignin(returnTo = '/teams') {
  const verifier = 'v'.repeat(64)
  const challenge = await challengeOf(verifier)
  sessionStorage.setItem(pending, JSON.stringify({ verifier, nonce: 'tab-nonce', challenge, returnTo }))
  return { verifier, challenge }
}

function renderCallback(query: string) {
  window.history.pushState({}, '', `/auth/callback?${query}`)
  return render(
    <BrowserRouter>
      <Gate />
      <Routes>
        <Route path="/auth/callback" element={<AuthCallbackPage />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </BrowserRouter>,
  )
}

beforeEach(() => { resetRequestTracking(); setSigninEnabled(null); resetAuthState() })
afterEach(() => { vi.unstubAllGlobals(); window.history.pushState({}, '', '/') })

describe('the GitHub callback', () => {
  it('strips code and state from the address bar before the completion request resolves', async () => {
    const { verifier, challenge } = await startedSignin()
    fakeBackend({ 'auth/status': ON, 'auth/github/web/complete': new Promise<never>(() => {}) })
    const state = signedState('tab-nonce', challenge)
    renderCallback(`code=the-code&state=${encodeURIComponent(state)}`)
    await waitFor(() => expect(calls.some((call) => call.path === 'auth/github/web/complete')).toBe(true))
    expect(window.location.search).toBe('')
    expect(window.location.pathname).toBe('/auth/callback')
    expect(calls.find((call) => call.path === 'auth/github/web/complete')!.body).toEqual({ code: 'the-code', state, code_verifier: verifier })
    expect(screen.getByRole('status')).toHaveTextContent('The code from GitHub has been removed from the address bar.')
  })

  it('test_callback_rejects_foreign_state: a state without this tab\'s nonce is refused with no request', async () => {
    const { challenge } = await startedSignin()
    fakeBackend({ 'auth/status': ON })
    renderCallback(`code=the-code&state=${encodeURIComponent(signedState('someone-elses-nonce', challenge))}`)
    await waitFor(() => expect(where()).toBe('/sign-in?error=github_state_invalid&returnTo=%2Fteams'))
    expect(calls.map((call) => call.path)).not.toContain('auth/github/web/complete')
    expect(window.location.search).not.toContain('the-code')
    expect(sessionStorage.getItem(pending)).toBeNull()
  })

  it('refuses a callback this tab never started, and a state whose challenge is not this tab\'s', async () => {
    fakeBackend({ 'auth/status': ON })
    renderCallback(`code=c&state=${encodeURIComponent(signedState('tab-nonce', 'x'.repeat(43)))}`)
    await waitFor(() => expect(where()).toContain('error=github_state_invalid'))
    const { challenge } = await startedSignin()
    expect(challenge).not.toBe('x'.repeat(43))
    renderCallback(`code=c&state=${encodeURIComponent(signedState('tab-nonce', 'x'.repeat(43)))}`)
    await waitFor(() => expect(sessionStorage.getItem(pending)).toBeNull())
    expect(calls.map((call) => call.path)).not.toContain('auth/github/web/complete')
  })

  it.each([
    ['https://evil.example/teams'], ['//evil.example/teams'], ['/\\evil.example'], ['/\t/evil.example/teams'], ['javascript:alert(1)'], ['teams'], ['/.//evil.example/x'], ['/a/..//evil.example'], [''],
  ])('an external returnTo falls back to /: %s', async (returnTo) => {
    expect(sameOriginPath(returnTo)).toBe('/')
    const { challenge } = await startedSignin(returnTo)
    fakeBackend({ 'auth/status': ON, 'auth/me': { body: ME }, 'auth/github/web/complete': { body: { session_token: 'sess-1', user: ME } } })
    renderCallback(`code=c&state=${encodeURIComponent(signedState('tab-nonce', challenge))}`)
    await waitFor(() => expect(where()).toBe('/'))
  })

  it('after sign-in the session header is sent and the key header is not, and a stored key is cleared', async () => {
    setOperatorToken('director-key-123')
    const { challenge } = await startedSignin('/teams?tab=x')
    fakeBackend({
      'auth/status': ON, 'auth/me': { body: ME }, 'auth/github/web/complete': { body: { session_token: 'sess-1', user: ME } },
      'agent-teams/presets': { body: [] },
    })
    renderCallback(`code=c&state=${encodeURIComponent(signedState('tab-nonce', challenge))}`)
    await waitFor(() => expect(where()).toBe('/teams?tab=x'))
    expect(getUserSession()).toBe('sess-1')
    expect(getOperatorToken()).toBeNull()
    // A key the factory no longer knows would be refused on these open routes, so they carry none (#2642).
    for (const { path, headers } of calls.filter((call) => call.path !== 'auth/me')) {
      expect(Object.keys(headers), path).toEqual(['content-type'])
    }
    // A caller that still hands in the key beside the session is refused before anything is sent (#2089, R1).
    const before = calls.length
    await expect(apiClient('agent-teams/presets', { method: 'POST', headers: { 'X-Synth-City-Operator-Token': 'director-key-123' } }))
      .rejects.toBeInstanceOf(CredentialConflictError)
    expect(calls).toHaveLength(before)
    // A key stored later in the tab does not ride along: the session is the one credential.
    setOperatorToken('later-key')
    await apiClient('agent-teams/presets', { method: 'POST' })
    expect(calls.at(-1)!.headers['x-synth-city-operator-token']).toBeUndefined()
    expect(calls.at(-1)!.headers['x-synth-city-user-session']).toBe('sess-1')
  })

  it('shows GitHub\'s refusal in plain words: not admitted, without the login the backend never returns', async () => {
    const { challenge } = await startedSignin()
    fakeBackend({ 'auth/status': ON, 'auth/github/web/complete': { status: 403, body: { detail: 'not_admitted' } } })
    renderCallback(`code=c&state=${encodeURIComponent(signedState('tab-nonce', challenge))}`)
    await waitFor(() => expect(where()).toBe('/sign-in?error=not_admitted&returnTo=%2Fteams'))
    expect(getUserSession()).toBeNull()
  })
})

function renderAt(path: string, routes: React.ReactNode = <Route path="*" element={<Where />} />, onSignInVisit?: (path: string) => void) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Gate />
      <SessionHeader />
      <Routes>
        <Route path="/sign-in" element={<><SignInPage /><Where onVisit={onSignInVisit} /></>} />
        {routes}
      </Routes>
    </MemoryRouter>,
  )
}

describe('the session gate and the header', () => {
  it('a 401 signin_required from /auth/me ends the session and redirects to /sign-in', async () => {
    setUserSession('sess-old')
    resetAuthState()
    fakeBackend({ 'auth/status': ON, 'auth/me': { status: 401, body: { detail: 'signin_required' } } })
    renderAt('/teams/3?tab=members')
    await waitFor(() => expect(where()).toBe('/sign-in?returnTo=%2Fteams%2F3%3Ftab%3Dmembers&reason=signed_out'))
    expect(getUserSession()).toBeNull()
    expect(screen.getByRole('alert')).toHaveTextContent("You've been signed out")
  })

  it.each(['user_session_invalid', 'local_session_requires_local_request'])('a session refused with %s on any read redirects too', async (detail) => {
    setUserSession('sess-1')
    resetAuthState()
    fakeBackend({ 'auth/status': ON, 'auth/me': { body: ME }, 'factory/work-items': { status: 401, body: { detail } } })
    renderAt('/work')
    await screen.findByRole('group', { name: 'Signed in as mpatel, member' })
    await act(async () => { await apiClient('factory/work-items').catch(() => undefined) })
    await waitFor(() => expect(where()).toBe('/sign-in?returnTo=%2Fwork&reason=signed_out'))
  })

  it('with sign-in on and no credential, a page sends the person to /sign-in', async () => {
    fakeBackend({ 'auth/status': ON })
    renderAt('/repositories')
    await waitFor(() => expect(where()).toBe('/sign-in?returnTo=%2Frepositories'))
    expect(screen.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeInTheDocument()
    expect(calls.map((call) => call.path)).not.toContain('auth/me')
  })

  it('sign-out calls /auth/sign-out, clears storage and goes to /sign-in', async () => {
    setUserSession('sess-1')
    resetAuthState()
    // #2284: the nav's open sections and recent pages belong to the person who leaves, so they go too.
    localStorage.setItem(PRODUCT_STORAGE_KEYS.navOpen, JSON.stringify(['teams']))
    localStorage.setItem(PRODUCT_STORAGE_KEYS.navRecent, JSON.stringify(['/teams']))
    const recentsChanged = vi.fn()
    const unsubscribe = subscribeRecent(recentsChanged)
    fakeBackend({ 'auth/status': ON, 'auth/me': { body: ME }, 'auth/sign-out': { status: 204 } })
    renderAt('/teams')
    const header = await screen.findByRole('group', { name: 'Signed in as mpatel, member' })
    expect(header).toHaveTextContent('mpatel · member')
    await userEvent.click(screen.getByRole('button', { name: 'Sign out' }))
    await waitFor(() => expect(where()).toBe('/sign-in'))
    const signOut = calls.find((call) => call.path === 'auth/sign-out')!
    expect(signOut.method).toBe('POST')
    expect(signOut.headers['x-synth-city-user-session']).toBe('sess-1')
    expect(getUserSession()).toBeNull()
    expect(localStorage.getItem(PRODUCT_STORAGE_KEYS.navOpen)).toBeNull()
    expect(localStorage.getItem(PRODUCT_STORAGE_KEYS.navRecent)).toBeNull()
    expect(recentsChanged).toHaveBeenCalled()
    unsubscribe()
  })

  // #2284: a failed read of /auth/me or /auth/status must not take the way out away from a stored session.
  it.each([
    ['/auth/me fails', { 'auth/status': ON, 'auth/me': { status: 500, body: { detail: 'boom' } } }],
    ['/auth/status fails', { 'auth/status': { status: 500, body: { detail: 'boom' } } }],
  ])('shows Sign out and ends the session when %s', async (_name, answers) => {
    setUserSession('sess-1')
    resetAuthState()
    fakeBackend({ ...answers, 'auth/sign-out': { status: 204 } })
    renderAt('/teams')
    await userEvent.click(await screen.findByRole('button', { name: 'Sign out' }))
    await waitFor(() => expect(where()).toBe('/sign-in'))
    expect(calls.some((call) => call.path === 'auth/sign-out')).toBe(true)
    expect(getUserSession()).toBeNull()
  })

  // #2284 (V2 review 1107): the Users page denies a known non-admin only. The real provider runs here: the page tests mock it.
  it.each([
    ['the status read is pending', { 'auth/status': new Promise<never>(() => {}) }, false, true],
    ['the status read fails', { 'auth/status': { status: 500, body: { detail: 'boom' } } }, true, false],
    ['the identity read fails', { 'auth/status': ON, 'auth/me': { status: 500, body: { detail: 'boom' } } }, true, false],
  ])('the Users page waits or reads, and does not deny, while the role is unknown: %s', async (_name, answers, reads, waits) => {
    setUserSession('sess-1')
    resetAuthState()
    fakeBackend({ ...answers, users: { body: [] }, 'agent-teams/presets': { body: { presets: [] } } })
    renderAt('/users', <Route path="users" element={<PermissionsProvider><UsersPage /></PermissionsProvider>} />)
    await waitFor(() => expect(calls.some((call) => call.path === 'users') || waits).toBe(true))
    if (waits) expect(screen.getByRole('status')).toHaveTextContent('Checking your access')
    expect(screen.queryByText('Only admins can view Users.')).not.toBeInTheDocument()
    expect(calls.some((call) => call.path === 'users')).toBe(reads)
  })

  it('with sign-in off nothing changes: no header, no redirect, /sign-in goes home, and an old session is dropped', async () => {
    setUserSession('sess-stale')
    resetAuthState()
    setOperatorToken('director-key-123')
    fakeBackend({ 'auth/status': OFF, 'agent-teams/presets': { body: [] }, 'factory/work-items': { body: [] } })
    const { container } = render(<MemoryRouter initialEntries={['/teams']}><Gate /><SessionHeader /><Where /></MemoryRouter>)
    await waitFor(() => expect(getUserSession()).toBeNull())
    expect(where()).toBe('/teams')
    expect(container.querySelector('[role="group"]')).toBeNull()
    expect(calls.map((call) => call.path)).toEqual(['auth/status'])
    await apiClient('agent-teams/presets', { method: 'POST' })
    expect(calls.at(-1)!.headers['x-synth-city-user-session']).toBeUndefined()
    expect(calls.at(-1)!.headers['x-synth-city-operator-token']).toBe('director-key-123')
    // As before sign-in existed, a read carries no key.
    await apiClient('factory/work-items')
    expect(calls.at(-1)!.headers['x-synth-city-operator-token']).toBeUndefined()
  })

  it('/sign-in with sign-in off returns to the page it was given', async () => {
    fakeBackend({ 'auth/status': OFF })
    renderAt('/sign-in?returnTo=%2Fwork')
    await waitFor(() => expect(where()).toBe('/work'))
  })

  it('test_forget_key_sends_no_key_afterwards', async () => {
    fakeBackend({
      'auth/status': ON,
      'fixture/public': { body: {} },
      'auth/me': (call) => call.headers['x-synth-city-operator-token'] === 'good-key'
        ? { body: { ...ME, credential: 'emergency_key', role: 'admin' } }
        : call.headers['x-synth-city-operator-token'] === 'no-such-key' ? { status: 503, body: { detail: 'operator_token_unconfigured' } }
          : { status: 401, body: { detail: 'operator_token_invalid' } },
    })
    const visited: string[] = []
    renderAt('/sign-in?returnTo=%2Fwork', undefined, (path) => visited.push(path))
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Use the emergency key' }))
    await user.type(keyField(), 'bad-key')
    await user.click(screen.getByRole('button', { name: 'Use key' }))
    expect(await screen.findByText('That key was rejected. Check it and try again.')).toBeInTheDocument()
    expect(getOperatorToken()).toBeNull()
    await user.clear(keyField())
    await user.type(keyField(), 'no-such-key')
    await user.click(screen.getByRole('button', { name: 'Use key' }))
    expect(await screen.findByText('This factory has no emergency key.')).toBeInTheDocument()
    expect(getOperatorToken()).toBeNull()
    await user.clear(keyField())
    await user.type(keyField(), 'good-key')
    await user.click(screen.getByRole('button', { name: 'Use key' }))
    await waitFor(() => expect(where()).toBe('/work'))
    expect(screen.getByRole('group', { name: 'Using the emergency key' })).toHaveTextContent('Emergency key · actions audited as such')
    const forgetAt = calls.length
    visited.length = 0
    await user.click(screen.getByRole('button', { name: 'Forget key' }))
    await waitFor(() => expect(where()).toBe('/sign-in?returnTo=%2Fwork'))
    expect(getOperatorToken()).toBeNull()
    await apiClient('fixture/public')
    expect(calls.at(-1)?.path).toBe('fixture/public')
    expect(calls.at(-1)?.headers['x-synth-city-operator-token']).toBeUndefined()
    expect(calls.slice(forgetAt).every((call) => call.method === 'GET')).toBe(true)
    expect(visited).toEqual(['/sign-in?returnTo=%2Fwork'])
  })

  it('test_forget_key_absent_when_signin_off', async () => {
    setOperatorToken('stored-key')
    resetAuthState()
    fakeBackend({ 'auth/status': OFF })
    renderAt('/work')
    await waitFor(() => expect(calls.filter(({ path }) => path === 'auth/status')).toHaveLength(1))
    expect(screen.queryByRole('button', { name: 'Forget key' })).not.toBeInTheDocument()
    expect(getOperatorToken()).toBe('stored-key')
    clearOperatorToken()
  })
})

describe('the sign-in page', () => {
  it('starts the web flow with a PKCE challenge of this tab\'s verifier and a nonce, and goes to GitHub', async () => {
    const assign = vi.fn()
    vi.stubGlobal('location', { ...window.location, assign, origin: window.location.origin })
    fakeBackend({ 'auth/status': ON, 'auth/github/web/start': { body: { authorize_url: 'https://github.test/login/oauth/authorize?x=1', state: 's' } } })
    setOperatorToken('removed-key')
    renderAt('/sign-in?returnTo=%2Fteams')
    await userEvent.click(await screen.findByRole('button', { name: 'Sign in with GitHub' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://github.test/login/oauth/authorize?x=1'))
    const stored = JSON.parse(sessionStorage.getItem(pending)!)
    const { body: sent, headers } = calls.find((call) => call.path === 'auth/github/web/start')!
    expect(headers).toEqual({ 'content-type': 'application/json' })
    clearOperatorToken()
    expect(sent).toEqual({ nonce: stored.nonce, code_challenge: await challengeOf(stored.verifier), select_account: false })
    expect(stored.verifier).toMatch(/^[A-Za-z0-9_-]{64}$/)
    expect(stored.nonce).toMatch(/^[A-Za-z0-9_-]{32}$/)
    expect(stored.returnTo).toBe('/teams')
  })

  it.each([
    ['not_admitted', 'This GitHub account is not admitted', 'Sign in with a different account', true],
    ['github_unavailable', "GitHub didn't answer", 'Try again', false],
  ])('shows %s in plain words, and its retry', async (code, title, retry, selectAccount) => {
    const assign = vi.fn()
    vi.stubGlobal('location', { ...window.location, assign, origin: window.location.origin })
    fakeBackend({ 'auth/status': ON, 'auth/github/web/start': { body: { authorize_url: '/x', state: 's' } } })
    renderAt(`/sign-in?error=${code}`)
    expect(await screen.findByRole('alert')).toHaveTextContent(title)
    expect(screen.getByRole('alert')).not.toHaveTextContent(code)
    await userEvent.click(await screen.findByRole('button', { name: retry }))
    await waitFor(() => expect(calls.find((call) => call.path === 'auth/github/web/start')?.body).toMatchObject({ select_account: selectAccount }))
  })

  it('shows signin_misconfigured with the emergency key first', async () => {
    fakeBackend({ 'auth/status': ON })
    renderAt('/sign-in?error=signin_misconfigured')
    expect(await screen.findByRole('alert')).toHaveTextContent("Sign-in isn't set up correctly")
    const buttons = screen.getAllByRole('button').map((button) => button.textContent)
    expect(buttons.indexOf('Use the emergency key')).toBeLessThan(buttons.indexOf('Sign in with GitHub'))
  })
})

describe('a key stored before the page knows sign-in is on', () => {
  const denied = { status: 401, body: { detail: 'signin_required' } }
  const withKey = (ok: Answer) => (call: Call) => call.headers['x-synth-city-operator-token'] === 'stored-key' ? ok : denied
  const pathCalls = (path: string) => calls.filter((call) => call.path === path)
  const startWithKey = () => { setOperatorToken('stored-key'); resetAuthState() }

  it('an early read refused with signin_required is retried once with the key, and the page stays', async () => {
    startWithKey()
    fakeBackend({ 'auth/status': new Promise<never>(() => {}), 'factory/work-items': withKey({ body: [{ id: 1 }] }) })
    renderAt('/work')
    await expect(apiClient('factory/work-items')).resolves.toEqual([{ id: 1 }])
    const [first, second] = pathCalls('factory/work-items')
    expect(pathCalls('factory/work-items')).toHaveLength(2)
    expect(first.headers['x-synth-city-operator-token']).toBeUndefined()
    expect(second.headers['x-synth-city-operator-token']).toBe('stored-key')
    expect(second.headers['x-synth-city-user-session']).toBeUndefined()
    expect(where()).toBe('/work')
  })

  it('a read refused again after the retry is sent exactly twice, then goes to /sign-in', async () => {
    startWithKey()
    fakeBackend({ 'auth/status': new Promise<never>(() => {}), 'factory/work-items': denied })
    renderAt('/work')
    await act(async () => { await expect(apiClient('factory/work-items')).rejects.toThrow() })
    expect(pathCalls('factory/work-items')).toHaveLength(2)
    await waitFor(() => expect(where()).toBe('/sign-in?returnTo=%2Fwork'))
  })

  it.each([
    ['a write (it carries the key already)', 'POST', () => startWithKey(), 'stored-key'],
    ['an OPTIONS request (only GET and HEAD are retried)', 'OPTIONS', () => startWithKey(), undefined],
    ['a read with no stored key', 'GET', () => resetAuthState(), undefined],
    ['a read once sign-in is known off', 'GET', () => { startWithKey(); setSigninEnabled(false) }, undefined],
    ['a read that sent a credential (a session)', 'GET', () => { setOperatorToken('stored-key'); setUserSession('sess-x'); resetAuthState() }, undefined],
  ])('is never retried for %s', async (_name, method, setup, keyHeader) => {
    setup()
    fakeBackend({ 'auth/status': new Promise<never>(() => {}), 'agent-teams/presets': denied })
    renderAt('/work')
    await act(async () => { await expect(apiClient('agent-teams/presets', { method })).rejects.toThrow() })
    expect(pathCalls('agent-teams/presets')).toHaveLength(1)
    expect(pathCalls('agent-teams/presets')[0].headers['x-synth-city-operator-token']).toBe(keyHeader)
  })

  it('is never retried for a read that sent its own credential (a terminal token), so a request never carries two', async () => {
    startWithKey()
    fakeBackend({ 'auth/status': new Promise<never>(() => {}), 'factory/work-items': denied })
    renderAt('/work')
    await act(async () => { await expect(apiClient('factory/work-items', { headers: { 'X-Synth-City-Terminal-Token': 'ticket-1' } })).rejects.toThrow() })
    expect(pathCalls('factory/work-items')).toHaveLength(1)
    expect(pathCalls('factory/work-items')[0].headers['x-synth-city-operator-token']).toBeUndefined()
  })

  it('a 401 with another code is not retried', async () => {
    startWithKey()
    fakeBackend({ 'auth/status': new Promise<never>(() => {}), 'factory/work-items': { status: 401, body: { detail: 'operator_token_required' } } })
    renderAt('/work')
    await act(async () => { await expect(apiClient('factory/work-items')).rejects.toThrow() })
    expect(pathCalls('factory/work-items')).toHaveLength(1)
  })
})

describe('the retry decision uses the state when the first read comes back (#2205, V1 and V2)', () => {
  const signinRequired = () => new Response(JSON.stringify({ detail: 'signin_required' }), { status: 401, headers: { 'Content-Type': 'application/json' } })

  it('on a cold page load, with the module fresh and sign-in not yet known, a stored key is retried once', async () => {
    vi.resetModules()
    const fresh = await import('../src/lib/api')
    const freshKey = await import('../src/features/agent-teams/operatorAuth')
    freshKey.setOperatorToken('stored-key')
    fakeBackend({ 'factory/work-items': (call) => call.headers['x-synth-city-operator-token'] === 'stored-key'
      ? { body: [{ id: 1 }] } : { status: 401, body: { detail: 'signin_required' } } })
    await expect(fresh.apiClient('factory/work-items')).resolves.toEqual([{ id: 1 }])
    const reads = calls.filter((call) => call.path === 'factory/work-items')
    expect(reads).toHaveLength(2)
    expect(reads[0].headers['x-synth-city-operator-token']).toBeUndefined()
    expect(reads[1].headers['x-synth-city-operator-token']).toBe('stored-key')
    expect(reads[1].headers['x-synth-city-user-session']).toBeUndefined()
  })

  it.each([
    ['sign-in turns out to be off', () => setSigninEnabled(false)],
    ['the key is forgotten', () => clearOperatorToken()],
    ['a session is stored', () => setUserSession('sess-late')],
  ])('no retry when, while the first read is pending, %s', async (name, change) => {
    setOperatorToken('stored-key')
    let release = () => {}
    const pending = new Promise<void>((resolve) => { release = resolve })
    calls = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ path: url.replace(/^\/api\/v1\//, ''), method: init.method ?? 'GET', headers: Object.fromEntries(new Headers(init.headers).entries()), body: undefined })
      if (calls.length === 1) await pending
      return signinRequired()
    }))
    const read = apiClient('factory/work-items')
    await waitFor(() => expect(calls).toHaveLength(1))
    change()
    release()
    await expect(read).rejects.toThrow()
    expect(calls).toHaveLength(1)
    if (name === 'sign-in turns out to be off') {
      // The off status stays: a later read carries no key, as on any sign-in-off factory.
      await apiClient('factory/work-items').catch(() => undefined)
      expect(calls.at(-1)!.headers['x-synth-city-operator-token']).toBeUndefined()
      expect(calls).toHaveLength(2)
    }
  })
})

describe('a retried read keeps the headers it was first sent with (#2205, V1 review 266)', () => {
  it.each([
    ['to a page with no scope user', '/work'],
    ['to another scope user', '/harnesses?scope_user=bob'],
  ])('the page moves %s while the first read is pending: the retry still carries the first scope user and the key', async (_name, moveTo) => {
    setOperatorToken('stored-key')
    window.history.pushState({}, '', '/harnesses?scope_user=alice')
    let release = () => {}
    const pending = new Promise<void>((resolve) => { release = resolve })
    calls = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
      calls.push({ path: url.replace(/^\/api\/v1\//, ''), method: init.method ?? 'GET', headers: Object.fromEntries(new Headers(init.headers).entries()), body: undefined })
      if (calls.length === 1) {
        await pending
        return new Response(JSON.stringify({ detail: 'signin_required' }), { status: 401, headers: { 'Content-Type': 'application/json' } })
      }
      return new Response(JSON.stringify([{ id: 1 }]), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }))
    const read = apiClient('factory/work-items')
    await waitFor(() => expect(calls).toHaveLength(1))
    expect(calls[0].headers['x-harness-scope-user']).toBe('alice')
    window.history.pushState({}, '', moveTo)
    release()
    await expect(read).resolves.toEqual([{ id: 1 }])
    expect(calls).toHaveLength(2)
    expect(calls[1].headers['x-harness-scope-user']).toBe('alice')
    expect(calls[1].headers['x-synth-city-operator-token']).toBe('stored-key')
    expect(calls[1].headers['x-synth-city-user-session']).toBeUndefined()
  })
})

describe('sign-out keeps its order whatever the page is doing (#2202)', () => {
  const json = (status: number, body: unknown = {}) =>
    new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  function deferred() {
    let resolve: (response: Response) => void = () => {}
    const promise = new Promise<Response>((done) => { resolve = done })
    return { promise, resolve }
  }
  /** A stand-in for a page whose reads poll, as the Observation-backed pages do. */
  function Poller() {
    useEffect(() => {
      const timer = setInterval(() => { apiClient('factory/work-items').catch(() => undefined) }, 15)
      return () => clearInterval(timer)
    }, [])
    return <Where />
  }
  const after = (from: number) => calls.slice(from).map((call) => `${call.method} ${call.path}`)

  async function signedInOnTeams(answers: Record<string, Answer | ((call: Call) => Answer)>) {
    setUserSession('sess-1')
    resetAuthState()
    fakeBackend({ 'auth/status': ON, 'auth/me': { body: ME }, 'factory/work-items': { body: [] }, 'auth/sign-out': { status: 204 }, ...answers })
    render(
      <MemoryRouter initialEntries={['/teams']}>
        <Gate />
        <SessionHeader />
        <Routes>
          <Route path="/sign-in" element={<><SignInPage /><Where /></>} />
          <Route path="/teams" element={<Poller />} />
        </Routes>
      </MemoryRouter>,
    )
    await screen.findByRole('group', { name: 'Signed in as mpatel, member' })
    await waitFor(() => expect(calls.some((call) => call.path === 'factory/work-items')).toBe(true))
  }

  it('leaves the page before revoking; no other request starts after the click; the revoke carries the session', async () => {
    let atRevoke = { where: '', session: 'unset' as string | null }
    await signedInOnTeams({ 'auth/sign-out': (call) => {
      atRevoke = { where: screen.getByTestId('where').textContent ?? '', session: getUserSession() }
      expect(call.headers['x-synth-city-user-session']).toBe('sess-1')
      return { status: 204 }
    } })
    const from = calls.length
    // A synchronous click: the handler runs before anything else can start a request.
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Sign out' })) })
    expect(getUserSession()).toBeNull()
    await waitFor(() => expect(after(from)).toContain('POST auth/sign-out'))
    await new Promise((r) => setTimeout(r, 100))
    expect(atRevoke).toEqual({ where: '/sign-in', session: null })
    expect(after(from)).toEqual(['POST auth/sign-out'])
    expect(await screen.findByRole('button', { name: 'Sign in with GitHub' })).toBeEnabled()
  })

  it('waits for a read already in flight before revoking', async () => {
    const slow = deferred()
    let reads = 0
    await signedInOnTeams({ 'factory/work-items': () => (++reads === 2 ? slow.promise : Promise.resolve(json(200, []))) as never })
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2))
    const from = calls.length
    // A synchronous click: the handler runs before anything else can start a request.
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Sign out' })) })
    await new Promise((r) => setTimeout(r, 100))
    expect(after(from)).toEqual([])
    slow.resolve(json(200, []))
    await waitFor(() => expect(after(from)).toEqual(['POST auth/sign-out']))
  })

  it('revokes after five seconds when a read is still pending, and its late 401 changes nothing', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const stuck = deferred()
      let reads = 0
      await signedInOnTeams({ 'factory/work-items': () => (++reads === 2 ? stuck.promise : Promise.resolve(json(200, []))) as never })
      await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2))
      const events: string[] = []
      const listen = () => events.push('signin-required')
      window.addEventListener('synth-city:signin-required', listen)
      const from = calls.length
      // A synchronous click: the handler runs before anything else can start a request.
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Sign out' })) })
      await act(async () => { await vi.advanceTimersByTimeAsync(4_900) })
      expect(after(from)).toEqual([])
      await act(async () => { await vi.advanceTimersByTimeAsync(200) })
      await waitFor(() => expect(after(from)).toEqual(['POST auth/sign-out']))
      stuck.resolve(json(401, { detail: 'signin_required' }))
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      window.removeEventListener('synth-city:signin-required', listen)
      expect(events).toEqual([])
      expect(after(from)).toEqual(['POST auth/sign-out'])
      expect(screen.getByTestId('where').textContent).toBe('/sign-in')
    } finally {
      vi.useRealTimers()
    }
  })

  it('while the revoke is pending, a new request is refused without the network and the page says Signing out', async () => {
    const revoke = deferred()
    await signedInOnTeams({ 'auth/status': { body: { ...ON.body, local_signin_available: true } }, 'auth/sign-out': () => revoke.promise as never })
    // A synchronous click: the handler runs before anything else can start a request.
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Sign out' })) })
    await waitFor(() => expect(calls.at(-1)!.path).toBe('auth/sign-out'))
    fireEvent.change(screen.getByLabelText('Code or link'), { target: { value: 'a-code' } })
    const from = calls.length
    await expect(apiClient('factory/work-items')).rejects.toBeInstanceOf(SignedOutError)
    await expect(fetchAuthStatus()).rejects.toBeInstanceOf(SignedOutError)
    expect(calls.length).toBe(from)
    const buttons = screen.getAllByRole('button', { name: /Signing out/ })
    expect(buttons).toHaveLength(2)
    for (const button of buttons) expect(button).toBeDisabled()
    revoke.resolve(json(204))
    expect(await screen.findByRole('button', { name: 'Sign in with GitHub' })).toBeEnabled()
  })

  it.each([
    ['a 5xx, then a 2xx', [503, 204], 2],
    ['a network error, then a 2xx', ['network', 204], 2],
    ['two failures', [503, 'network'], 2],
    ['a 401 (the session had already ended)', [401], 1],
  ] as const)('the revoke answers %s: the tab is signed out after the expected tries, and requests start again', async (_name, answers, tries) => {
    let n = 0
    await signedInOnTeams({ 'auth/sign-out': () => {
      const answer = answers[Math.min(n++, answers.length - 1)]
      return (answer === 'network' ? Promise.reject(new TypeError('Failed to fetch')) : Promise.resolve(json(answer, { detail: 'x' }))) as never
    } })
    // A synchronous click: the handler runs before anything else can start a request.
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Sign out' })) })
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sign in with GitHub' })).toBeEnabled(), { timeout: 3000 })
    expect(calls.filter((call) => call.path === 'auth/sign-out')).toHaveLength(tries)
    expect(getUserSession()).toBeNull()
    const from = calls.length
    await apiClient('factory/work-items').catch(() => undefined)
    expect(after(from)).toEqual(['GET factory/work-items'])
  })
})

describe('a read sent before a session that sign-out then ends (#2202, V2 review 269)', () => {
  it('is never retried with a key stored later: its answer belongs to the ended session', async () => {
    // (a) A key is stored and sign-in is not known yet, so this read goes out with no credential.
    setOperatorToken('stored-key')
    let release: (response: Response) => void = () => {}
    const held = new Promise<Response>((resolve) => { release = resolve })
    calls = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
      const path = String(url).replace(/^\/api\/v1\//, '').split('?')[0]
      calls.push({ path, method: (init.method ?? 'GET').toUpperCase(), headers: Object.fromEntries(new Headers(init.headers).entries()), body: undefined })
      if (path === 'factory/work-items' && calls.filter((c) => c.path === path).length === 1) return held
      if (path === 'auth/sign-out') return new Response(null, { status: 204 })
      return new Response(JSON.stringify([]), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }))
    const read = apiClient('factory/work-items')
    await waitFor(() => expect(calls).toHaveLength(1))
    expect(calls[0].headers['x-synth-city-operator-token']).toBeUndefined()
    // (b) While it is pending the person signs in, then stores a key again through a Director-key prompt.
    clearOperatorToken()
    setUserSession('sess-1')
    setOperatorToken('later-key')
    // (c) They sign out: the generation moves on, the session is cleared, the key stays.
    const events: string[] = []
    const listen = () => events.push('signin-required')
    window.addEventListener('synth-city:signin-required', listen)
    // The read is still in flight, so sign-out waits its five seconds before revoking.
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      const ending = endSession()
      await vi.advanceTimersByTimeAsync(5_100)
      await ending
    } finally {
      vi.useRealTimers()
    }
    expect(getUserSession()).toBeNull()
    expect(getOperatorToken()).toBe('later-key')
    // (d) The held read answers 401 signin_required now. Every other retry condition holds; the ended session stops it.
    release(new Response(JSON.stringify({ detail: 'signin_required' }), { status: 401, headers: { 'Content-Type': 'application/json' } }))
    await expect(read).rejects.toThrow()
    window.removeEventListener('synth-city:signin-required', listen)
    expect(calls.filter((c) => c.path === 'factory/work-items')).toHaveLength(1)
    expect(calls.filter((c) => c.path === 'auth/sign-out')).toHaveLength(1)
    expect(calls.some((c) => c.headers['x-synth-city-operator-token'] === 'later-key')).toBe(false)
    expect(events).toEqual([])
  })
})

describe('a revoke that does not answer cannot hold the sign-out (#2202, V1 review 1008)', () => {
  type Attempt = { session: string; signal: AbortSignal; resolve: (response: Response) => void; reject: (error: Error) => void }
  let attempts: Attempt[] = []
  /** A revoke whose every try waits until the test answers it, recording the session and signal it was given. */
  const heldRevoke = vi.fn((session: string, signal: AbortSignal) => new Promise<Response>((resolve, reject) => {
    attempts.push({ session, signal, resolve, reject })
  }))
  let signingOutEvents = 0
  const countSigningOut = () => { signingOutEvents++ }

  beforeEach(() => {
    attempts = []
    heldRevoke.mockClear()
    signingOutEvents = 0
    window.addEventListener(SIGNING_OUT_EVENT, countSigningOut)
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
    window.removeEventListener(SIGNING_OUT_EVENT, countSigningOut)
  })

  /** Sign out of `session` with nothing in flight; returns whether endSession has settled. */
  function signOut(session: string, revoke = heldRevoke) {
    setUserSession(session)
    let settled = false
    const ending = endSession(revoke).then(() => { settled = true })
    return { ending, settled: () => settled }
  }

  it('gives each try five seconds, tries once more, and lowers the barrier at the latest 11 s after the wait', async () => {
    const out = signOut('sess-A')
    await vi.advanceTimersByTimeAsync(4_999)
    expect(attempts).toHaveLength(1)
    expect(attempts[0].signal.aborted).toBe(false)
    expect(isSigningOut()).toBe(true)
    await vi.advanceTimersByTimeAsync(1)
    expect(attempts[0].signal.aborted).toBe(true)
    await vi.advanceTimersByTimeAsync(1_000)
    expect(attempts).toHaveLength(2)
    expect(attempts[1].session).toBe('sess-A')
    await vi.advanceTimersByTimeAsync(4_999)
    expect(out.settled()).toBe(false)
    await vi.advanceTimersByTimeAsync(1)
    await out.ending
    expect(attempts[1].signal.aborted).toBe(true)
    expect(isSigningOut()).toBe(false)
    expect(signingOutEvents).toBe(2)
    expect(getUserSession()).toBeNull()
    // V1's case: a minute later nothing more has happened, and requests go out again.
    await vi.advanceTimersByTimeAsync(49_000)
    expect(heldRevoke).toHaveBeenCalledTimes(2)
    fakeBackend({ 'factory/work-items': { body: [] } })
    await apiClient('factory/work-items')
    expect(calls.map((call) => call.path)).toEqual(['factory/work-items'])
  })

  it('a first try that does not answer and a second that does: two tries, done 5 s + 1 s after the wait', async () => {
    const out = signOut('sess-A')
    await vi.advanceTimersByTimeAsync(6_000)
    expect(attempts).toHaveLength(2)
    attempts[1].resolve(new Response(null, { status: 204 }))
    await vi.advanceTimersByTimeAsync(0)
    await out.ending
    expect(out.settled()).toBe(true)
    expect(attempts[1].signal.aborted).toBe(false)
    expect(isSigningOut()).toBe(false)
    expect(heldRevoke).toHaveBeenCalledTimes(2)
  })

  it('the real revoke hands its signal to fetch, so a try past its deadline is cancelled', async () => {
    fakeBackend({ 'auth/sign-out': { status: 204 } })
    const controller = new AbortController()
    await revokeSession('sess-A', controller.signal)
    const init = vi.mocked(fetch).mock.calls[0][1]!
    expect(init.signal).toBe(controller.signal)
    expect(init.method).toBe('POST')
    expect(calls[0].headers['x-synth-city-user-session']).toBe('sess-A')
  })

  it('late answers from timed-out tries change nothing for the session that follows', async () => {
    const unhandled: unknown[] = []
    const onUnhandled = (reason: unknown) => { unhandled.push(reason) }
    process.on('unhandledRejection', onUnhandled)
    const signinRequired: string[] = []
    const onSigninRequired = () => signinRequired.push('signin-required')
    window.addEventListener('synth-city:signin-required', onSigninRequired)
    try {
      const out = signOut('sess-A')
      await vi.advanceTimersByTimeAsync(11_000)
      await out.ending
      expect(isSigningOut()).toBe(false)
      // The person signs in again, and a page read with the new session is in flight.
      setUserSession('sess-B')
      let release: (response: Response) => void = () => {}
      fakeBackend({ 'factory/work-items': () => new Promise<never>((resolve) => { release = resolve as never }) as never })
      const read = apiClient<string[]>('factory/work-items')
      await vi.advanceTimersByTimeAsync(0)
      // Now both timed-out tries answer: the first with a 200, the second by failing.
      attempts[0].resolve(new Response(null, { status: 200 }))
      attempts[1].reject(new TypeError('Failed to fetch'))
      await vi.advanceTimersByTimeAsync(10_000)
      vi.useRealTimers()
      await new Promise((resolve) => setTimeout(resolve, 0))
      await new Promise((resolve) => setTimeout(resolve, 0))
      expect(isSigningOut()).toBe(false)
      expect(signingOutEvents).toBe(2)
      expect(getUserSession()).toBe('sess-B')
      expect(heldRevoke).toHaveBeenCalledTimes(2)
      release(new Response(JSON.stringify(['ok']), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      await expect(read).resolves.toEqual(['ok'])
      fakeBackend({ 'factory/work-items': { body: [] } })
      await apiClient('factory/work-items')
      expect(calls[0].headers['x-synth-city-user-session']).toBe('sess-B')
      expect(signinRequired).toEqual([])
      expect(unhandled).toEqual([])
      // Signing out of the new session revokes the new session, never the old one.
      const revoked: string[] = []
      await endSession(async (session) => { revoked.push(session); return new Response(null, { status: 204 }) })
      expect(revoked).toEqual(['sess-B'])
    } finally {
      process.off('unhandledRejection', onUnhandled)
      window.removeEventListener('synth-city:signin-required', onSigninRequired)
    }
  })
})
