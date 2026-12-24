import { useEffect } from 'react'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BrowserRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../src/App'
import { actorFetch } from '../src/features/agent-mail/actorAuth'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { SessionHeader } from '../src/features/auth/SessionHeader'
import { SignInPage } from '../src/features/auth/SignInPage'
import { resetAuthState, useSessionGate } from '../src/features/auth/useSession'
import { apiFetch, clearUserSession, getUserSession, isSigningOut, resetRequestTracking, setSigninEnabled, setUserSession } from '../src/lib/api'
import { allowRemembered, safeToLoad, sessionToAskAbout } from '../src/lib/authHeaders'
import { PRODUCT_STORAGE_KEYS } from '../src/lib/browserStorageMigration'
import { loadPage } from '../src/lib/pageLoad'

// SI-A10 (#2643): a session that the browser keeps for all tabs. The backend is faked at fetch. The other tab is a change
// of localStorage with the event that a browser sends for it, and loading the page is recorded, not done.
vi.mock('../src/lib/pageLoad', () => ({ loadPage: vi.fn() }))
// The pages of the whole app: one that reads something as soon as it is shown.
vi.mock('../src/components/layout/MainLayout', () => ({
  MainLayout: () => { useEffect(() => { void apiFetch('teams') }, []); return <SessionHeader /> },
}))

const REMEMBERED = PRODUCT_STORAGE_KEYS.rememberedSession
const ON = { signin_enabled: true, device_flow_enabled: false, github_signin_available: true, local_signin_available: true, remembered_sessions: true }
const PEOPLE: Record<string, string> = { 'ana-session': 'ana', 'ben-session': 'ben', 'ben-newer': 'ben', 'own-session': 'olga', 'the-key': 'key' }
let calls: { path: string; credential: string | null }[] = []
let status: object = ON
let answers: Record<string, () => Response | Promise<Response>> = {}
const json = (code: number, body: unknown = {}) => new Response(JSON.stringify(body), { status: code })

beforeEach(() => {
  sessionStorage.clear(); localStorage.clear()
  calls = []; status = ON; answers = {}
  resetRequestTracking()
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const path = url.replace(/^\/api\/v1\//, '')
    const headers = new Headers(init.headers)
    const credential = headers.get('x-synth-city-user-session') ?? headers.get('x-synth-city-operator-token')
    calls.push({ path, credential })
    if (answers[path]) return answers[path]()
    if (path === 'auth/status') return json(200, status)
    if (path === 'auth/me') return json(200, { github_login: PEOPLE[credential ?? ''], display_name: '', role: 'member' })
    if (path === 'projects') return json(200, { projects: [], active_project_id: null })
    if (path === 'providers') return json(200, { providers: [] })
    return json(200, { token: 'mail-token' })
  }))
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); localStorage.clear(); window.history.pushState({}, '', '/') })

function Gate() { useSessionGate(); return null }

/** What a browser does when it loads this tab: memory starts again, storage stays. */
async function load(address = '/teams') {
  cleanup()
  vi.mocked(loadPage).mockClear()
  resetRequestTracking(); setSigninEnabled(null); resetAuthState()
  window.history.pushState({}, '', address)
  render(
    <BrowserRouter>
      <Gate />
      <Routes><Route path="/sign-in" element={<SignInPage />} /><Route path="*" element={<SessionHeader />} /></Routes>
    </BrowserRouter>,
  )
  await waitFor(() => expect(calls.some(({ path }) => path === 'auth/status')).toBe(true))
  await act(async () => { await new Promise((done) => setTimeout(done, 0)) })
}
/** Load the page the way the tab has just asked for. */
const follow = () => load(vi.mocked(loadPage).mock.calls.at(-1)![0] ?? window.location.pathname + window.location.search)

function otherTab(session: string | null, event: Event = new StorageEvent('storage', { key: REMEMBERED })) {
  if (session === null) localStorage.removeItem(REMEMBERED)
  else localStorage.setItem(REMEMBERED, session)
  act(() => { window.dispatchEvent(event) })
}
/** Locks that another tab holds: each request waits until the test lets it through. */
function holdLocks() {
  const held: (() => void)[] = []
  const names: string[] = []
  vi.stubGlobal('navigator', Object.create(navigator, { locks: { value: {
    request: (name: string, work: () => unknown) => { names.push(name); return new Promise((done) => held.push(() => done(work()))) },
  } } }))
  return { release: () => held.shift()!(), names }
}
/** Storage that refuses what `refuses` says, as a full or blocked one does. */
function refuse(method: 'getItem' | 'setItem' | 'removeItem', refuses: (area: Storage, key: string) => boolean) {
  const works = Storage.prototype[method] as (...args: string[]) => string | null
  vi.spyOn(Storage.prototype, method).mockImplementation(function (this: Storage, ...args: string[]) {
    if (refuses(this, args[0])) throw new DOMException('refused', 'QuotaExceededError')
    return works.apply(this, args)
  } as never)
}
const signedInAs = (name: string) => screen.findByRole('group', { name: `Signed in as ${name}, member` })
const click = async (name: string | RegExp) => userEvent.click(await screen.findByRole('button', { name }))

describe('tabs that share the remembered session', () => {
  it.each([['/sign-in?returnTo=%2Fteams', '/teams'], ['/sign-in', '/']])('follow a sign-in and a sign-out in another tab: %s', async (address, opens) => {
    await load(address)
    otherTab('ana-session')
    expect(loadPage).toHaveBeenCalledExactlyOnceWith(opens)
    await follow()
    await signedInAs('ana')
    refuse('getItem', (area) => area === localStorage)
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(loadPage).not.toHaveBeenCalled() // Refused is not signed out.
    vi.restoreAllMocks()
    otherTab(null)
    expect(loadPage).toHaveBeenCalledExactlyOnceWith(undefined)
    await follow()
    expect(await screen.findByRole('button', { name: 'Sign in with GitHub' })).toBeInTheDocument()
  })

  it.each(['storage', 'pageshow', 'visibilitychange', 'the first status'])(
    'stop sending when the person changes, and never send as the new one before the page loads (%s)', async (event) => {
      let answerStatus: (response: Response) => void = () => {}
      localStorage.setItem(REMEMBERED, 'ana-session')
      if (event === 'the first status') answers['auth/status'] = () => new Promise((resolve) => { answerStatus = resolve })
      await load()
      localStorage.setItem(REMEMBERED, 'ben-session')
      await apiFetch('teams')
      expect(calls.at(-1)).toEqual({ path: 'teams', credential: event === 'the first status' ? null : 'ana-session' })
      await act(async () => {
        if (event === 'the first status') answerStatus(json(200, ON))
        else (event === 'visibilitychange' ? document : window).dispatchEvent(new Event(event))
      })
      await waitFor(() => expect(loadPage).toHaveBeenCalledOnce())
      await expect(apiFetch('teams')).rejects.toThrow('Signing out.')
      expect(calls.some(({ credential }) => credential === 'ben-session')).toBe(false)
    })

  it('do not load again while the factory does not keep people signed in', async () => {
    status = { signin_enabled: true, device_flow_enabled: false }
    sessionStorage.setItem(PRODUCT_STORAGE_KEYS.userSession, 'own-session')
    await load()
    otherTab('ben-session')
    answers['auth/sign-out'] = () => json(403)
    await click('Sign out')
    await waitFor(() => expect(isSigningOut()).toBe(false))
    otherTab('ben-newer')
    expect(screen.getByRole('button', { name: 'Sign in with GitHub' })).toBeVisible()
    expect(loadPage).not.toHaveBeenCalled()
    expect(screen.queryByRole('alert')).toBeNull()
  })
})

describe('a session that the browser still keeps', () => {
  it.each([true, false])('is not used and not deleted while the factory does not offer it (sign-in on: %s)', async (on) => {
    status = { signin_enabled: on, device_flow_enabled: false }
    localStorage.setItem(REMEMBERED, 'ana-session')
    await load()
    await apiFetch('teams')
    expect(calls.map(({ credential }) => credential)).toEqual(calls.map(() => null))
    expect(localStorage.getItem(REMEMBERED)).toBe('ana-session')
    otherTab('ben-session')
    expect(loadPage).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: 'Sign in with GitHub' }) !== null).toBe(on)
  })

  it.each<[string, () => Response, string | null, boolean]>([
    ['offers it', () => json(200, ON), 'ana-session', true],
    ['fails', () => json(500), null, true],
    ['offers it, but the tab has its own', () => json(200, ON), 'own-session', false],
  ])('the pages wait to learn whose requests they send: the status %s', async (_name, answer, sender, waits) => {
    if (!waits) sessionStorage.setItem(PRODUCT_STORAGE_KEYS.userSession, 'own-session')
    localStorage.setItem(REMEMBERED, 'ana-session')
    resetAuthState()
    window.history.pushState({}, '', '/teams')
    let answerStatus: (response: Response) => void = () => {}
    answers['auth/status'] = () => new Promise((resolve) => { answerStatus = resolve })
    render(<App />)
    await waitFor(() => expect(calls.some(({ path }) => path === 'auth/status')).toBe(true))
    expect(calls.some(({ path }) => path === 'teams')).toBe(!waits)
    await act(async () => { answerStatus(answer()) })
    await waitFor(() => expect(calls).toContainEqual({ path: 'teams', credential: sender }))
    expect(calls.filter(({ path }) => path === 'teams')).toHaveLength(1)
  })
})

describe('a tab with a credential of its own', () => {
  const own = { session: () => setUserSession('own-session'), key: () => setOperatorToken('the-key') }

  it.each(['session', 'key'] as const)('its %s is untouched by other tabs, and it asks before it uses the remembered session', async (kind) => {
    void own[kind]()
    await load()
    otherTab('ana-session')
    otherTab(null)
    otherTab('ben-session')
    await apiFetch('teams')
    expect(loadPage).not.toHaveBeenCalled()
    expect(calls.at(-1)!.credential).toBe(kind === 'key' ? 'the-key' : 'own-session')

    await click(kind === 'key' ? 'Forget key' : 'Sign out')
    await waitFor(() => expect(loadPage).toHaveBeenCalledOnce())
    await follow()
    expect(await screen.findByRole('button', { name: 'Continue as ben' })).toBeInTheDocument()
    await load('/sign-in?returnTo=%2Fteams')
    expect(getUserSession()).toBeNull()
    localStorage.setItem(REMEMBERED, 'ana-session') // The page still offers Ben, so a click must not continue as Ana.
    await click('Continue as ben')
    expect(loadPage).not.toHaveBeenCalled()
    otherTab('ben-session')
    await click('Continue as ben')
    expect(loadPage).toHaveBeenCalledExactlyOnceWith('/teams')
    await follow()
    await signedInAs('ben')
  })

  it.each([
    ['session', 'until space is free'], ['key', 'until space is free'], ['session', 'always'], ['key', 'always'],
  ] as const)('keeps its %s and asks when that ends, also if its storage is full (%s)', async (kind, full) => {
    localStorage.setItem(REMEMBERED, 'ana-session')
    const key = PRODUCT_STORAGE_KEYS[kind === 'key' ? 'operator' : 'userSession']
    sessionStorage.setItem(key, kind === 'key' ? 'the-key' : 'own-session')
    refuse('setItem', (area) => area === sessionStorage && (full === 'always' || area.getItem(key) !== null))
    await load()
    await apiFetch('teams')
    expect(calls.some(({ credential }) => credential === 'ana-session')).toBe(false)
    await click(kind === 'key' ? 'Forget key' : 'Sign out')
    await waitFor(() => expect(isSigningOut()).toBe(full !== 'always'))
    // What cannot be saved is lost when the page loads again, so then the page stays.
    if (full === 'always') expect(loadPage).not.toHaveBeenCalled()
    else await follow()
    expect(await screen.findByRole('button', { name: 'Continue as ana' })).toBeInTheDocument()
    expect(getUserSession()).toBeNull()
    vi.restoreAllMocks()
    void own.session()
    expect(safeToLoad()).toBe(true) // With a credential of its own, nothing can be taken by mistake.
  })

  it.each([
    ['session', 'ana-session'], ['key', 'ana-session'], ['session', 'ben-session'],
  ] as const)('a new %s that its storage refuses does not leave the tab with the person before (%s)', async (kind, before) => {
    localStorage.setItem(REMEMBERED, 'ana-session')
    if (before === 'ben-session') void setUserSession(before)
    await load()
    expect(getUserSession()).toBe(before)
    refuse('setItem', (area) => area === sessionStorage)
    void own[kind]()
    expect(getUserSession()).toBeNull()
  })

  it.each([
    ['session', 'all'], ['key', 'all'], ['session', 'only it'], ['key', 'only it'],
  ] as const)('its %s that cannot be read does not count as missing (refused: %s)', async (kind, refused) => {
    localStorage.setItem(REMEMBERED, 'ana-session')
    void own[kind]()
    const entry = PRODUCT_STORAGE_KEYS[kind === 'key' ? 'operator' : 'userSession']
    await load()
    refuse('getItem', (area, key) => area === sessionStorage && (refused === 'all' || key === entry)) // While the page is open: what it has read stays true, and nobody else comes in.
    expect(getUserSession()).toBe(kind === 'key' ? null : 'own-session')
    await load()
    await apiFetch('teams')
    expect(calls.at(-1)).toEqual({ path: 'teams', credential: null })
    if (kind === 'key') clearOperatorToken()
    else void own.session()
    expect(getUserSession()).toBe(kind === 'key' ? null : 'own-session') // What this page has just stored, it knows.
    expect(safeToLoad()).toBe(kind === 'session') // Nobody can tell whether the next page would still ask.
    vi.restoreAllMocks()
    expect(getUserSession()).toBe(kind === 'key' ? null : 'own-session') // A key that was forgotten unread: the tab asks.
  })

  it.each(['signs in for all tabs', 'signs in for all tabs, without a sign-out before', 'would continue'])(
    'stays signed out while its old session cannot be removed, and the next person %s', async (next) => {
      localStorage.setItem(REMEMBERED, 'ben-session')
      void own.session()
      await load()
      refuse('removeItem', (area, key) => area === sessionStorage && key === PRODUCT_STORAGE_KEYS.userSession)
      if (!next.includes('without')) await click('Sign out')
      if (next.includes('signs in')) await expect(setUserSession('ben-newer', { remember: true })).resolves.toBe('browser')
      else await screen.findByRole('alert')
      const before = calls.length
      act(() => { document.dispatchEvent(new Event('visibilitychange')) })
      await apiFetch('teams')
      expect(calls.slice(before)).toEqual([{ path: 'teams', credential: null }])
      expect(sessionToAskAbout()).toBeNull()
      expect(screen.queryByRole('button', { name: /Continue as/ })).toBeNull()
      setOperatorToken('the-key')
      expect(safeToLoad()).toBe(false) // The next page would find the old session first.
      clearOperatorToken()
      expect(loadPage).not.toHaveBeenCalled()
      // The way out: a sign-in for this tab replaces the old session. Or the browser removes it after all, and the tab asks.
      if (next.includes('without')) {
        void setUserSession('ana-session')
        expect([getUserSession(), safeToLoad()]).toEqual(['ana-session', true])
      } else {
        vi.restoreAllMocks()
        expect(sessionToAskAbout()).toBe(localStorage.getItem(REMEMBERED))
        expect([getUserSession(), safeToLoad()]).toEqual([null, true])
        expect(sessionStorage.getItem(PRODUCT_STORAGE_KEYS.userSession)).toBeNull()
      }
    })

  it.each(['code', 'key'])('asks also after the factory refused its key, and someone else can sign in with a %s', async (way) => {
    localStorage.setItem(REMEMBERED, 'ben-session')
    setOperatorToken('the-key')
    expect(sessionToAskAbout()).toBeNull()
    clearOperatorToken()
    expect(getUserSession()).toBeNull()
    await load()
    expect(screen.getByRole('button', { name: 'Sign in with GitHub', hidden: true })).not.toBeVisible()
    await click('Sign in as someone else')
    expect(screen.getByRole('button', { name: 'Sign in with GitHub' })).toBeVisible()
    expect(getUserSession()).toBeNull()
    answers['auth/local/complete'] = () => json(200, { session_token: 'own-session' })
    if (way === 'key') await click('Use the emergency key')
    await userEvent.type(screen.getByLabelText(way === 'key' ? /^Director key/ : 'Code or link', { selector: 'input' }), 'the-key')
    await click(way === 'key' ? 'Use key' : 'Sign in')
    await waitFor(() => expect(loadPage).toHaveBeenCalledExactlyOnceWith('/teams'))
  })

  it('does not offer a remembered session that has ended, and forgets it', async () => {
    localStorage.setItem(REMEMBERED, 'ben-session')
    resetAuthState()
    void setUserSession('own-session')
    void clearUserSession()
    expect(getUserSession()).toBeNull()
    answers['auth/me'] = () => json(401, { detail: 'user_session_invalid' })
    await load('/sign-in')
    expect(await screen.findByRole('button', { name: 'Sign in with GitHub' })).toBeVisible()
    expect(localStorage.getItem(REMEMBERED)).toBeNull()
  })
})

describe('the end of a remembered session', () => {
  it.each([
    ['the refused one', 'ana-session', null], ['a newer one', 'ben-newer', 'ben-newer'],
  ])('a late 401 clears only the session that the request carried: %s', async (_name, stored, left) => {
    localStorage.setItem(REMEMBERED, 'ana-session')
    await load()
    answers.teams = () => { localStorage.setItem(REMEMBERED, stored); return json(401, { detail: 'user_session_invalid' }) }
    await act(async () => { await apiFetch('teams') })
    expect(localStorage.getItem(REMEMBERED)).toBe(left)
    // The newer one belongs to a person who signed in, so this tab follows instead of asking for a sign-in.
    expect(vi.mocked(loadPage).mock.calls).toHaveLength(left ? 1 : 0)
  })

  const unreachable = /Signed out here\.\s*The factory could not be reached, so the session may still be valid there\./
  it.each<[string, () => Response | Promise<Response>, RegExp | null]>([
    ['204', () => new Response(null, { status: 204 }), null],
    ['401', () => json(401), null],
    ['403', () => json(403), /Signed out here\.\s*The factory did not confirm it, so the session may still be valid there\./],
    ['500', () => json(500), unreachable],
    ['no answer in time', () => new Promise(() => {}), unreachable],
  ])('a sign-out clears first, then revokes, and says what the factory answered: %s', async (_name, answer, message) => {
    localStorage.setItem(REMEMBERED, 'ana-session')
    await load()
    let atRevoke: string | null = 'not asked'
    answers['auth/sign-out'] = () => { atRevoke = localStorage.getItem(REMEMBERED); return answer() }
    vi.useFakeTimers({ shouldAdvanceTime: true })
    screen.getByRole('button', { name: 'Sign out' }).click()
    await act(async () => { await vi.advanceTimersByTimeAsync(12_000) })
    vi.useRealTimers()
    expect(atRevoke).toBeNull()
    expect(loadPage).toHaveBeenCalledOnce()
    await follow()
    await screen.findByRole('button', { name: 'Sign in with GitHub' })
    if (message) expect(screen.getByRole('alert')).toHaveTextContent(message)
    else expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each(['another tab holds the lock', 'the browser refuses to remove it', 'the browser refuses to read it'])(
    'a sign-out that cannot clear the browser says so, and this tab does not use the session again: %s', async (why) => {
      localStorage.setItem(REMEMBERED, 'ana-session')
      await load()
      const locks = why.includes('lock') ? holdLocks() : null
      if (!locks) refuse(why.includes('read') ? 'getItem' : 'removeItem', (area) => area === localStorage)
      answers['auth/sign-out'] = () => json(403)
      vi.useFakeTimers({ shouldAdvanceTime: true })
      screen.getByRole('button', { name: 'Sign out' }).click()
      await act(async () => { await vi.advanceTimersByTimeAsync(6_000) })
      vi.useRealTimers()
      expect(calls.at(-1)).toEqual({ path: 'auth/sign-out', credential: 'ana-session' })
      expect(screen.getByRole('alert')).toHaveTextContent(/could not be removed from this browser/)
      act(() => { document.dispatchEvent(new Event('visibilitychange')) })
      expect(loadPage).not.toHaveBeenCalled()
      expect(getUserSession()).toBeNull()
      expect(screen.queryByRole('button', { name: /Continue as/ })).toBeNull()
      vi.restoreAllMocks()
      // Loading the page by hand does not bring the person back either: the tab asks.
      await load(window.location.pathname + window.location.search)
      expect(await screen.findByRole('button', { name: 'Continue as ana' })).toBeInTheDocument()
      locks?.release()
      if (locks) expect(localStorage.getItem(REMEMBERED)).toBeNull()
    })

  it.each([
    ['removeItem', true, 204], ['removeItem', true, 403], ['removeItem', false, 204], ['getItem', true, 403], ['getItem', false, 204],
  ] as const)('a refused %s for its own session does not stop the sign-out (offered: %s, answer %i)', async (method, offered, code) => {
    status = { ...ON, remembered_sessions: offered }
    void setUserSession('own-session')
    await load()
    refuse(method, (area, key) => area === sessionStorage && key === PRODUCT_STORAGE_KEYS.userSession)
    answers['auth/sign-out'] = () => new Response(null, { status: code })
    await click('Sign out')
    expect(await screen.findByRole('alert')).toHaveTextContent(/could not be removed from this browser/)
    expect(calls.at(-1)).toEqual({ path: 'auth/sign-out', credential: 'own-session' })
    await apiFetch('teams')
    expect(calls.at(-1)).toEqual({ path: 'teams', credential: null })
    expect(loadPage).not.toHaveBeenCalled()
    expect(PRODUCT_STORAGE_KEYS.userSession in { ...sessionStorage }).toBe(method === 'removeItem') // Unreadable, but removed.
    void setUserSession('ben-session')
    expect(getUserSession()).toBe('ben-session') // The next person's session is not taken for the old one.
  })

  it.each([['Ben signs in in another tab', 'ben-session'], ['the lock comes late', null]])(
    'what counts is what the browser keeps when the factory has answered: %s', async (_name, left) => {
      localStorage.setItem(REMEMBERED, 'ana-session')
      await load()
      const locks = left === null ? holdLocks() : null
      let finish: (response: Response) => void = () => {}
      answers['auth/sign-out'] = () => new Promise((resolve) => { finish = resolve })
      vi.useFakeTimers({ shouldAdvanceTime: true })
      screen.getByRole('button', { name: 'Sign out' }).click()
      await act(async () => { await vi.advanceTimersByTimeAsync(locks ? 5_500 : 100) })
      expect(calls.at(-1)).toEqual({ path: 'auth/sign-out', credential: 'ana-session' })
      if (locks) locks.release()
      else otherTab(left)
      expect(loadPage).not.toHaveBeenCalled()
      await act(async () => { finish(json(200)); await vi.advanceTimersByTimeAsync(10) })
      expect(loadPage).toHaveBeenCalledExactlyOnceWith('/sign-in')
      expect(localStorage.getItem(REMEMBERED)).toBe(left)
    })

  it('writing and deleting wait for the same lock', async () => {
    const { release, names } = holdLocks()
    localStorage.setItem(REMEMBERED, 'ana-session')
    resetAuthState()
    allowRemembered(true)
    const cleared = clearUserSession()
    expect(getUserSession()).toBeNull()
    // Another tab writes while this one waits. The comparison happens inside the lock, so it sees the newer value.
    localStorage.setItem(REMEMBERED, 'ben-session')
    release()
    await cleared
    expect(localStorage.getItem(REMEMBERED)).toBe('ben-session')
    const written = setUserSession('ben-newer', { remember: true })
    expect(localStorage.getItem(REMEMBERED)).toBe('ben-session')
    release()
    await written
    expect(localStorage.getItem(REMEMBERED)).toBe('ben-newer')
    expect(new Set(names).size).toBe(1)
  })
})

describe('what the browser keeps', () => {
  it('nothing while the factory does not offer it', async () => {
    resetAuthState()
    await expect(setUserSession('ana-session', { remember: true })).resolves.toBe('tab')
    expect(localStorage).toHaveLength(0)
  })

  it('only the session, also when a key and a Mail token were in the tab', async () => {
    allowRemembered(true)
    setOperatorToken('the-key')
    await actorFetch('external/agent-mail/threads')
    expect(JSON.stringify({ ...sessionStorage })).toContain('mail-token')
    void setUserSession('own-session')
    await expect(setUserSession('ana-session', { remember: true })).resolves.toBe('browser')
    await actorFetch('external/agent-mail/threads')
    expect({ ...localStorage }).toEqual({ [REMEMBERED]: 'ana-session' })
    expect(JSON.stringify({ ...sessionStorage })).not.toMatch(/own-session|the-key|mail-token/)
    clearOperatorToken() // There is none, so this must not make the tab ask.
    expect(getUserSession()).toBe('ana-session')
  })

  it.each(['setItem', 'getItem'] as const)('nothing when it refuses %s: the session stays in this tab, and the caller learns it', async (method) => {
    allowRemembered(true)
    refuse(method, (area) => area === localStorage)
    await expect(setUserSession('ana-session', { remember: true })).resolves.toBe('tab')
    vi.restoreAllMocks()
    expect(getUserSession()).toBe('ana-session')
    expect({ ...localStorage }).toEqual({})
  })
})
