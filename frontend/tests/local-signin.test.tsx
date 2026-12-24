import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { StrictMode } from 'react'
import { BrowserRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { getOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { completeLocalSignin } from '../src/features/auth/api'
import { SessionHeader } from '../src/features/auth/SessionHeader'
import { SignInPage } from '../src/features/auth/SignInPage'
import { resetAuthState, useSessionGate } from '../src/features/auth/useSession'
import { endSession, getUserSession, resetRequestTracking, setSigninEnabled, setUserSession, SignedOutError } from '../src/lib/api'

// SI-A9 (#2642): signing in with a one-time code on the factory's own computer. The backend is faked at fetch.

type Answer = { status?: number; body?: unknown }
type Call = { path: string; body: unknown; credentials: string[]; address: string }
const CODE = 'c'.repeat(32)
const LOCAL = { signin_enabled: true, device_flow_enabled: false, github_signin_available: false, local_signin_available: true }
const COMPLETE = 'auth/local/complete'
const invalid = 'This code does not work. It may be used, expired or replaced by a newer one.'
let calls: Call[] = []

/** The gate refuses a sent key that it does not know on every route, open ones too. */
function fakeBackend(status: object | null, complete: () => Answer | Promise<Answer> = () => ({ body: { session_token: 'new-session' } })) {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const path = url.replace(/^\/api\/v1\//, '')
    const credentials = [...new Headers(init.headers).keys()].filter((name) => name.startsWith('x-synth-city-'))
    calls.push({ path, credentials, body: init.body && JSON.parse(String(init.body)), address: window.location.href })
    const answers: Record<string, () => Answer | Promise<Answer>> = {
      'auth/status': () => status ? { body: status } : { status: 500 }, [COMPLETE]: complete, 'auth/me': () => ({ status: 500 }), 'auth/sign-out': () => ({}),
      'auth/github/web/start': () => new Promise(() => {}),
    }
    const answer = credentials.includes('x-synth-city-operator-token')
      ? { status: 401, body: { detail: 'operator_token_invalid' } } : await answers[path]()
    return new Response(JSON.stringify(answer.body ?? {}), { status: answer.status ?? 200 })
  }))
}

function Gate() { useSessionGate(); return null }
function RouterAddress() { const { pathname, search, hash } = useLocation(); return <output>{pathname + search + hash}</output> }

function open(address: string) {
  window.history.pushState({}, '', address)
  return render(
    <StrictMode>
      <BrowserRouter>
        <Gate />
        <RouterAddress />
        <Routes>
          <Route path="/sign-in" element={<SignInPage />} />
          <Route path="*" element={<SessionHeader />} />
        </Routes>
      </BrowserRouter>
    </StrictMode>,
  )
}
const fetchMock = () => vi.mocked(fetch).mock.calls as [string, RequestInit?][]
const ended = () => fetchMock().filter(([url, init]) =>
  url.endsWith('auth/sign-out') && new Headers(init?.headers).get('x-synth-city-user-session') === 'new-session')
const signIn = () => screen.findByRole('button', { name: 'Sign in' })
const redemptions = () => calls.filter(({ path }) => path === COMPLETE)
const routerAddress = () => document.querySelector('output')!.textContent
const everythingStored = () => JSON.stringify([{ ...sessionStorage }, { ...localStorage }])

beforeEach(() => { sessionStorage.clear(); localStorage.clear(); resetRequestTracking(); setSigninEnabled(null); resetAuthState() })
afterEach(() => { vi.unstubAllGlobals(); window.history.pushState({}, '', '/') })

describe('a sign-in link', () => {
  it('leaves the address before the first request, and is redeemed only by the click', async () => {
    fakeBackend(LOCAL)
    open(`/sign-in?returnTo=%2Fteams#code=${CODE}`)
    expect(await screen.findByText('Sign in as the first admin on this computer')).toBeInTheDocument()
    await waitFor(() => expect(calls.length).toBeGreaterThan(0))
    expect(calls.map(({ address }) => address).join()).not.toContain(CODE)
    expect(routerAddress()).toBe('/sign-in?returnTo=%2Fteams')
    expect(everythingStored()).not.toContain(CODE)
    expect(redemptions()).toHaveLength(0)
    await userEvent.click(await signIn())
    await waitFor(() => expect(routerAddress()).toBe('/teams'))
    expect(redemptions().map(({ body }) => body)).toEqual([{ code: CODE, client: 'browser' }])
    expect(getUserSession()).toBe('new-session')
    expect(everythingStored()).not.toContain(CODE)
  })

  it('works in a tab that already shows the page, and Back does not bring the code back', async () => {
    fakeBackend(LOCAL)
    open('/sign-in')
    await screen.findByLabelText('Code or link')
    // The browser does not load the page again for an address that differs only after the "#".
    act(() => { window.location.hash = `code=${CODE}` })
    await waitFor(() => expect(screen.queryByLabelText('Code or link')).not.toBeInTheDocument())
    expect(window.location.href).not.toContain(CODE)
    await waitFor(() => expect(routerAddress()).toBe('/sign-in'))
    await userEvent.click(await signIn())
    await waitFor(() => expect(routerAddress()).toBe('/'))
    act(() => window.history.back())
    await screen.findByLabelText('Code or link')
    expect(window.location.href).not.toContain(CODE)
    expect(redemptions()).toHaveLength(1)
  })

  it.each([
    ['a stored session', () => setUserSession('old-session')],
    ['a removed or wrong key', () => setOperatorToken('removed-key')],
  ])('%s does not stop the page, is not sent, and is replaced', async (_name, store) => {
    store()
    resetAuthState()
    fakeBackend(LOCAL)
    open(`/sign-in#code=${CODE}`)
    await userEvent.click(await signIn())
    await waitFor(() => expect(getUserSession()).toBe('new-session'))
    expect(getOperatorToken()).toBeNull()
    const open_ = calls.filter(({ path }) => path === 'auth/status' || path === COMPLETE)
    expect(open_.length).toBeGreaterThan(1)
    expect(open_.flatMap(({ credentials }) => credentials)).toEqual([])
  })

  it.each([
    [400, 'local_code_invalid', invalid, false],
    [403, 'local_signin_requires_local_request', "Local sign-in works only on the factory's own computer, at localhost, or through an SSH tunnel.", false],
    [404, 'signin_not_configured', 'Sign-in is unavailable on this factory.', false],
    [500, 'boom', 'The factory did not answer. Try again.', true],
  ])('a refusal %i %s has its own sentence; only an unanswered code stays for another try', async (status, detail, sentence, kept) => {
    fakeBackend(LOCAL, () => ({ status, body: { detail } }))
    open(`/sign-in#code=${CODE}`)
    await userEvent.click(await signIn())
    expect(await screen.findByRole('alert')).toHaveTextContent(sentence)
    expect(screen.queryByLabelText('Code or link') === null).toBe(kept)
    expect(getUserSession()).toBeNull()
  })

  it.each([
    ['signs out', () => setUserSession('old-session'), 'Sign out'],
    ['forgets the key', () => setOperatorToken('a-key'), 'Forget key'],
    ['only leaves', () => undefined, null],
  ])('an answer that comes after the person %s is not used, and its session is ended', async (_name, store, button) => {
    let answer: (value: Answer) => void = () => {}
    store()
    resetAuthState()
    fakeBackend(LOCAL, () => new Promise((resolve) => { answer = resolve }))
    open('/teams')
    await waitFor(() => expect(calls.length).toBeGreaterThan(0))
    act(() => { window.history.pushState({}, '', `/sign-in#code=${CODE}`); window.dispatchEvent(new PopStateEvent('popstate')) })
    await userEvent.click(await signIn())
    await waitFor(() => expect(redemptions()).toHaveLength(1))
    act(() => { window.history.pushState({}, '', '/work'); window.dispatchEvent(new PopStateEvent('popstate')) })
    if (button) await userEvent.click(await screen.findByRole('button', { name: button }))
    const at = routerAddress()
    await act(async () => { answer({ body: { session_token: 'new-session' } }) })
    await waitFor(() => expect(ended()).toHaveLength(1))
    expect(getUserSession()).toBeNull()
    expect(routerAddress()).toBe(at)
  })

  it.each([
    ['forgets the key', async () => { await userEvent.click(screen.getByRole('button', { name: 'Forget key' })) }],
    ['uses the emergency key', async () => {
      await userEvent.click(screen.getByRole('button', { name: 'Use the emergency key' }))
      await userEvent.type(screen.getByLabelText(/^Director key/, { selector: 'input' }), 'another-key')
      await userEvent.click(screen.getByRole('button', { name: 'Use key' }))
      await screen.findByText('That key was rejected. Check it and try again.')
      await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    }],
    ['starts with GitHub', async () => { await userEvent.click(screen.getByRole('button', { name: 'Sign in with GitHub' })) }],
  ])('a person who %s on the page cancels a running sign-in, and can try again', async (_name, choose) => {
    let answer: (value: Answer) => void = () => {}
    setOperatorToken('a-key')
    resetAuthState()
    fakeBackend({ ...LOCAL, github_signin_available: true }, () => new Promise((resolve) => { answer = resolve }))
    open(`/sign-in?returnTo=%2Fteams#code=${CODE}`)
    await userEvent.click(await signIn())
    await waitFor(() => expect(redemptions()).toHaveLength(1))
    await choose()
    const key = getOperatorToken()
    // The form does not wait for the old answer.
    expect(screen.getByText('This sign-in was cancelled. Run synth-city sign-in for a new code.')).toBeInTheDocument()
    await userEvent.type(screen.getByLabelText('Code or link'), 'new-code')
    expect(await signIn()).toBeEnabled()
    await act(async () => { answer({ body: { session_token: 'new-session' } }) })
    await waitFor(() => expect(ended()).toHaveLength(1))
    expect(getUserSession()).toBeNull()
    expect(getOperatorToken()).toBe(key)
    expect(routerAddress()).toBe('/sign-in?returnTo=%2Fteams')
    expect(screen.getByLabelText('Code or link')).toHaveValue('new-code')
  })

  it('a late refusal of a cancelled sign-in leaves the next code alone', async () => {
    let answer: (value: Answer) => void = () => {}
    setOperatorToken('a-key')
    resetAuthState()
    fakeBackend(LOCAL, () => new Promise((resolve) => { answer = resolve }))
    open(`/sign-in#code=${CODE}`)
    await userEvent.click(await signIn())
    await waitFor(() => expect(redemptions()).toHaveLength(1))
    await userEvent.click(screen.getByRole('button', { name: 'Forget key' }))
    await userEvent.type(screen.getByLabelText('Code or link'), 'new-code')
    await act(async () => { answer({ status: 400, body: { detail: 'local_code_invalid' } }); await new Promise((resolve) => setTimeout(resolve, 20)) })
    expect(screen.getByLabelText('Code or link')).toHaveValue('new-code')
    expect(screen.getByRole('alert')).toHaveTextContent('This sign-in was cancelled.')
  })

  it('a click on Forget key before the sign-in keeps the code from the link', async () => {
    setOperatorToken('a-key')
    resetAuthState()
    fakeBackend(LOCAL)
    open(`/sign-in#code=${CODE}`)
    await userEvent.click(await screen.findByRole('button', { name: 'Forget key' }))
    expect(getOperatorToken()).toBeNull()
    await userEvent.click(await signIn())
    await waitFor(() => expect(getUserSession()).toBe('new-session'))
  })

  it('a sign-in request from before a sign-out is refused when it answers, whichever page made it', async () => {
    let answer: (value: Answer) => void = () => {}
    setUserSession('old-session')
    fakeBackend(LOCAL, () => new Promise((resolve) => { answer = resolve }))
    const redeemed = completeLocalSignin(CODE)
    const refused = expect(redeemed).rejects.toBeInstanceOf(SignedOutError)
    await endSession()
    answer({ body: { session_token: 'new-session' } })
    await refused
    expect(calls.filter(({ path }) => path === 'auth/sign-out')).toHaveLength(2)
  })

  it('says why it cannot be used when this browser is not on the factory\'s computer', async () => {
    fakeBackend({ ...LOCAL, local_signin_available: false })
    open(`/sign-in#code=${CODE}`)
    expect(await screen.findByRole('alert')).toHaveTextContent("Local sign-in works only on the factory's own computer")
    expect(screen.getByText('This address needs GitHub sign-in or an SSH tunnel.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Sign in' })).not.toBeInTheDocument()
  })
})

describe('the sign-in page without a link', () => {
  it.each([['the code', ` ${CODE} `], ['the whole link', `http://localhost:8000/sign-in#code=${CODE}`]])('names the command and takes %s', async (_name, pasted) => {
    fakeBackend(LOCAL)
    open('/sign-in')
    expect(await screen.findByText('synth-city sign-in')).toBeInTheDocument()
    expect(await signIn()).toBeDisabled()
    await userEvent.type(screen.getByLabelText('Code or link'), pasted)
    await userEvent.click(await signIn())
    await waitFor(() => expect(redemptions().map(({ body }) => body)).toEqual([{ code: CODE, client: 'browser' }]))
  })

  it.each([
    ['local only', {}, false, true],
    ['GitHub only', { github_signin_available: true, local_signin_available: false }, true, false],
    ['both', { github_signin_available: true }, true, true],
    ['neither', { local_signin_available: false }, false, false],
    ['an older controller', { github_signin_available: undefined, local_signin_available: undefined }, true, false],
  ])('offers what this factory has: %s', async (_name, status, github, local) => {
    fakeBackend({ ...LOCAL, ...status })
    open('/sign-in')
    await waitFor(() => expect(screen.getByRole('button', { name: 'Use the emergency key' })).toBeEnabled())
    expect(screen.queryByRole('button', { name: 'Sign in with GitHub' }) !== null).toBe(github)
    expect(screen.queryByLabelText('Code or link') !== null).toBe(local)
    expect(screen.queryByText('This address needs GitHub sign-in or an SSH tunnel.') !== null).toBe(!github && !local)
  })

  it.each([['/sign-in', LOCAL], ['/sign-in', null], ['/teams', LOCAL], ['/teams', null]])('a wrong key can be forgotten at %s with the status %o', async (address, status) => {
    setOperatorToken('wrong-key')
    resetAuthState()
    fakeBackend(status)
    open(address)
    await userEvent.click(await screen.findByRole('button', { name: 'Forget key' }))
    expect(getOperatorToken()).toBeNull()
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Forget key' })).not.toBeInTheDocument())
  })
})
