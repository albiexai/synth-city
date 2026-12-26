import { useEffect, useSyncExternalStore } from 'react'
import { act, cleanup, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BrowserRouter, MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from '../src/App'
import { recordPath } from '../src/components/layout/recentPages'
import { Sidebar } from '../src/components/layout/Sidebar'
import { ProviderProvider } from '../src/contexts/ProviderContext'
import { SidebarContext } from '../src/contexts/SidebarContext'
import { actorFetch } from '../src/features/agent-mail/actorAuth'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { AuthCallbackPage } from '../src/features/auth/AuthCallbackPage'
import { base64url } from '../src/features/auth/api'
import { SessionHeader } from '../src/features/auth/SessionHeader'
import { SignInPage, UnlessBlocked } from '../src/features/auth/SignInPage'
import { finishSignin, goAsNewPerson, requestAuthRefresh, resetAuthState, useSessionGate, useSharedSessionPending } from '../src/features/auth/useSession'
import { deleteBridgeAttachment } from '../src/features/cc-bridge/api'
import { useTerminal } from '../src/features/cc-bridge/useTerminal'
import { anonymousApiClient, apiFetch, clearUserSession, endSession, getUserSession, isSigningOut, resetRequestTracking, setSigninEnabled, stopSending } from '../src/lib/api'
import { migrateBrowserStorage, PRODUCT_STORAGE_KEYS } from '../src/lib/browserStorageMigration'
import { askedEverywhere, cancelRemember, isBlocked, loadsWhenRestored, offerRemembered, sessionAnswered, sessionToRevoke, setUserSession, signOutEnded } from '../src/lib/pageCredential'
import { loadPage } from '../src/lib/pageLoad'

// SI-A10 (#2643): a session that the browser keeps for all tabs. The backend is faked at fetch. The other tab is a change
// of localStorage with the event that a browser sends for it, and loading the page is recorded, not done.
vi.mock('../src/lib/pageLoad', () => ({ loadPage: vi.fn() }))
vi.mock('@xterm/xterm', () => ({ Terminal: class { options = {}; loadAddon() {} open() {} clear() {} dispose() {} attachCustomKeyEventHandler() {} } }))
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { fit() {} } }))
vi.mock('@xterm/addon-webgl', () => ({ WebglAddon: class {} }))
vi.mock('@xterm/addon-web-links', () => ({ WebLinksAddon: class {} }))
// The pages of the whole app: one that reads something as soon as it is shown.
vi.mock('../src/components/layout/MainLayout', () => ({
  MainLayout: () => { useEffect(() => { void apiFetch('teams') }, []); return <SessionHeader /> },
}))

const REMEMBERED = PRODUCT_STORAGE_KEYS.rememberedSession
const ON = { signin_enabled: true, device_flow_enabled: false, github_signin_available: true, local_signin_available: true, remembered_sessions: true }
const [OLGA, KEY, ANA, BEN, NEW, LOADS] = ['own-session', 'the-key', 'ana-session', 'ben-session', 'new-key', 'loads']
const OWN = { session: PRODUCT_STORAGE_KEYS.userSession, key: PRODUCT_STORAGE_KEYS.operator, ask: PRODUCT_STORAGE_KEYS.askFirst }
const PEOPLE: Record<string, string> = { 'ana-session': 'ana', 'ben-session': 'ben', 'ben-newer': 'ben', 'own-session': 'olga', 'the-key': 'key' }
let calls: { path: string; credential: string | null }[] = []
let status: object = ON
let answers: Record<string, () => Response | Promise<Response>> = {}
const json = (code: number, body: unknown = {}) => new Response(JSON.stringify(body), { status: code })

beforeEach(() => {
  sessionStorage.clear(); localStorage.clear()
  calls = []; status = ON; answers = {}
  resetRequestTracking()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} }) // For the checkbox.
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const path = url.replace(/^\/api\/v1\//, '')
    const headers = new Headers(init.headers)
    const credential = headers.get('x-synth-city-user-session') ?? headers.get('x-synth-city-operator-token')
    calls.push({ path, credential })
    if (answers[path]) return answers[path]()
    if (path === 'auth/status') return json(200, status)
    if (path === 'auth/me') return json(200, { github_login: PEOPLE[credential ?? ''], display_name: '', role: 'member' })
    return json(200, { projects: [], active_project_id: null, providers: [], token: 'mail-token' })
  }))
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); vi.useRealTimers(); localStorage.clear(); window.history.pushState({}, '', '/') })

function Gate() { useSessionGate(); return null }
function Pages() { return useSharedSessionPending() ? null : <SessionHeader /> }

const turn = () => new Promise<void>((done) => { setTimeout(done, 0) })

/** What a browser does when it loads this tab: memory starts again, storage stays. */
async function load(address = '/teams') {
  cleanup()
  vi.mocked(loadPage).mockClear()
  resetRequestTracking(); setSigninEnabled(null); resetAuthState()
  window.history.pushState({}, '', address)
  await act(async () => { render(
    <UnlessBlocked>
      <BrowserRouter>
        <Gate />
        <Routes><Route path="/sign-in" element={<SignInPage />} /><Route path="/auth/callback" element={<AuthCallbackPage />} /><Route path="*" element={<Pages />} /></Routes>
      </BrowserRouter>
    </UnlessBlocked>,
  ) })
  await act(turn)
}
/** Load the page the way the tab has just asked for. */
const follow = () => load(vi.mocked(loadPage).mock.calls.at(-1)![0] ?? window.location.pathname + window.location.search)

function otherTab(session: string | null, event: Event = new StorageEvent('storage', { key: REMEMBERED })) {
  if (session === null) localStorage.removeItem(REMEMBERED)
  else localStorage.setItem(REMEMBERED, session)
  act(() => { window.dispatchEvent(event) })
}
/** A lock that another tab holds until the test lets it go. */
function holdLock(): () => void {
  let release = () => {}
  const request = (_name: string, ...rest: unknown[]) => new Promise((done, fail) => {
    const work = rest.pop() as () => unknown
    const signal = (rest[0] as LockOptions | undefined)?.signal
    signal?.addEventListener('abort', () => fail(signal.reason))
    release = () => { if (!signal?.aborted) done(work()) }
  })
  vi.stubGlobal('navigator', Object.create(navigator, { locks: { value: { request } } }))
  return () => release()
}
/** Storage that refuses what `refuses` says, as a full or blocked one does, or that ignores it without an error. */
function refuse(method: 'getItem' | 'setItem' | 'removeItem', refuses: (area: Storage, key: string) => boolean | 'ignored') {
  const works = Storage.prototype[method] as (...args: string[]) => string | null
  vi.spyOn(Storage.prototype, method).mockImplementation(function (this: Storage, ...args: string[]) {
    const refused = refuses(this, args[0])
    if (refused === true) throw new DOMException('refused', 'QuotaExceededError')
    return refused ? null : works.apply(this, args)
  } as never)
}
const signedInAs = (name: string) => screen.findByRole('group', { name: `Signed in as ${name}, member` })
const click = async (name: string | RegExp) => userEvent.click(await screen.findByRole('button', { name }))
/** By the header's menu, which a factory with required sign-in shows, or by the one button. */
const signOut = async (item = 'Sign out') => {
  await click(/^Sign out( options)?$/)
  const choice = screen.queryByRole('menuitem', { name: item })
  if (choice) await userEvent.click(choice)
}

describe('tabs that share the remembered session', () => {
  it.each([['/sign-in?returnTo=%2Fteams', '/teams'], ['/sign-in', '/']])('follow a sign-in and a sign-out in another tab: %s', async (address, opens) => {
    await load(address)
    otherTab('ana-session')
    expect(loadPage).toHaveBeenCalledExactlyOnceWith(opens)
    await follow()
    await signedInAs('ana')
    otherTab(null)
    expect(loadPage).toHaveBeenCalledExactlyOnceWith(undefined)
    await follow()
    expect(await screen.findByRole('button', { name: 'Sign in with GitHub' })).toBeInTheDocument()
  })

  it.each(['storage', 'pageshow', 'visibilitychange', 'a new status'])(
    'stop sending when the person changes, and never send as the new one before the page loads (%s)', async (event) => {
      localStorage.setItem(REMEMBERED, 'ana-session')
      await load()
      localStorage.setItem(REMEMBERED, 'ben-session')
      await apiFetch('teams')
      expect(calls.at(-1)).toEqual({ path: 'teams', credential: 'ana-session' })
      await act(async () => {
        if (event === 'a new status') await requestAuthRefresh()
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
    answers['auth/sign-out'] = () => { window.history.replaceState({}, '', '/sign-in?returnTo=%2Fteams'); return json(403) }
    await click('Sign out')
    await waitFor(() => expect(isSigningOut()).toBe(false))
    otherTab('ben-newer')
    expect([sessionStorage.getItem(OWN.ask), window.location.search]).toEqual([null, '?returnTo=%2Fteams']) // The end of the sign-out does not move the person again.
    expect(screen.getByRole('button', { name: 'Sign in with GitHub' })).toBeVisible()
    expect(loadPage).not.toHaveBeenCalled()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each([true, false])('do not use and not delete it while the factory does not offer it (sign-in on: %s)', async (on) => {
    status = { signin_enabled: on, device_flow_enabled: false, ...(on ? {} : { remembered_sessions: true }) }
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
  ])('wait to learn whose requests they send: the status %s', async (_name, answer, sender, waits) => {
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
  it.each(['session', 'key'] as const)('its %s is untouched by other tabs, and it does not take the remembered session when that ends', async (kind) => {
    sessionStorage.setItem(OWN[kind], kind === 'key' ? KEY : OLGA)
    await load()
    otherTab('ana-session')
    otherTab(null)
    otherTab('ben-session')
    await apiFetch('teams')
    expect(loadPage).not.toHaveBeenCalled()
    expect(calls.at(-1)!.credential).toBe(kind === 'key' ? KEY : OLGA)
    await (kind === 'key' ? click('Forget key') : signOut())
    await waitFor(() => expect(loadPage).toHaveBeenCalledOnce())
    await follow()
    calls = []
    otherTab('ana-session')
    await load('/sign-in?returnTo=%2Fteams') // The mark stays over a page load.
    await apiFetch('teams')
    expect(new Set(calls.filter(({ credential }) => credential).map(({ path, credential }) => `${path} ${credential}`))).toEqual(new Set([`auth/me ${ANA}`])) // For the name in the question.
    expect(loadPage).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Sign in with GitHub' })).toBeEnabled()
  })

  it.each(['code', 'key'])('stays signed out when that has ended, and someone can sign in there with a %s', async (way) => {
    localStorage.setItem(REMEMBERED, 'ben-session')
    sessionStorage.setItem(OWN.ask, '1')
    await load('/sign-in?returnTo=%2Fteams')
    answers['auth/local/complete'] = () => json(200, { session_token: 'own-session' })
    if (way === 'key') await click('Use the emergency key')
    await userEvent.type(screen.getByLabelText(way === 'key' ? /^Director key/ : 'Code or link', { selector: 'input' }), 'the-key')
    await click(way === 'key' ? 'Use key' : 'Sign in')
    await waitFor(() => expect(loadPage).toHaveBeenCalledExactlyOnceWith('/teams'))
  })
})

describe('the end of a remembered session', () => {
  it('a late 401 clears only the session that the request carried', async () => {
    localStorage.setItem(REMEMBERED, ANA)
    await load()
    answers.teams = () => { localStorage.setItem(REMEMBERED, 'ben-newer'); return json(401, { detail: 'user_session_invalid' }) }
    await act(async () => { await apiFetch('teams') })
    expect(localStorage.getItem(REMEMBERED)).toBe('ben-newer')
    expect(loadPage).toHaveBeenCalledOnce() // Ben has signed in, so this tab follows instead of asking for a sign-in.
  })

  // Only a 2xx says that the factory did it: a 401 can also refuse only this request.
  describe.each([['this session', false], ['everywhere', true]])('a sign-out of %s', (_what, everywhere) => {
    it.each<[string, () => Response | Promise<Response>, number, 'ended' | 'refused' | 'unreachable']>([
      ['2xx', () => json(200, { ended_sessions: 3 }), 1, 'ended'], ['401', () => json(401), 1, 'refused'], ['403', () => json(403), 1, 'refused'],
      ['500', () => json(500), 2, 'unreachable'], ['no answer in time', () => new Promise(() => {}), 2, 'unreachable'],
      ['no network', () => Promise.reject(new TypeError('down')), 2, 'unreachable'],
    ])('clears first, then asks the factory, and the sign-in page says what it did: %s', async (_name, answer, tries, outcome) => {
      localStorage.setItem(REMEMBERED, ANA)
      await load()
      const path = everywhere ? 'auth/sign-out-everywhere' : 'auth/sign-out'
      let atRevoke: string | null = 'not asked'
      answers[path] = () => { atRevoke = localStorage.getItem(REMEMBERED); return answer() }
      if (everywhere) await signOut('Sign out everywhere')
      else await click('Sign out options')
      vi.useFakeTimers({ shouldAdvanceTime: true })
      if (everywhere) screen.getByRole('button', { name: 'Sign out everywhere' }).click()
      else screen.getByRole('menuitem', { name: 'Sign out' }).click()
      await act(async () => { await vi.advanceTimersByTimeAsync(12_000) })
      vi.useRealTimers()
      expect(atRevoke).toBeNull()
      expect(calls.filter((call) => call.path.startsWith('auth/sign-out'))).toEqual(Array(tries).fill({ path, credential: ANA }))
      const ended = outcome === 'ended'
      const reason = ended ? null : everywhere ? 'everywhere_unconfirmed' : outcome
      expect(loadPage).toHaveBeenCalledExactlyOnceWith(reason ? `/sign-in?reason=${reason}` : '/sign-in')
      // What the next page shows.
      await load(vi.mocked(loadPage).mock.lastCall![0]!)
      expect(says()).toEqual(ended ? [everywhere ? 'Signed out everywhere' : 'Signed out'] : [])
      if (ended) expect([screen.queryByRole('alert'), screen.queryByText(everywhere ? 'The factory has ended all your sessions.' : 'The factory has ended your session.')]).toEqual([null, expect.anything()])
      else expect(screen.getByRole('alert')).toHaveTextContent(everywhere ? /did not confirm it, so all your sessions.* may still be valid/
        : outcome === 'refused' ? /The factory refused the request, so the session may still be valid there/ : /The factory could not be reached or had an error, so the session may still be valid there/)
    })
  })

  /** What the sign-in page says that the factory has confirmed. */
  const says = () => ['Signed out everywhere', 'Signed out'].filter((title) => screen.queryByText(title))
  const KINDS = [['Signed out everywhere', 'synthCityEndedEverywhere', 'auth/sign-out-everywhere'], ['Signed out', 'synthCityEndedSession', 'auth/sign-out']] as const
  const confirmed = async (path: string) => {
    localStorage.setItem(REMEMBERED, ANA)
    await load()
    answers[path] = () => json(200, { ended_sessions: 3 })
    await signOut(path.endsWith('everywhere') ? 'Sign out everywhere' : 'Sign out')
    if (path.endsWith('everywhere')) await click('Sign out everywhere')
    await waitFor(() => expect(loadPage).toHaveBeenCalledOnce())
  }

  it.each(['a new tab', 'after a refusal', 'without required sign-in'])('an address never says that the factory has ended a session: %s', async (when) => {
    if (when.startsWith('after')) {
      localStorage.setItem(REMEMBERED, ANA)
      await load()
      answers['auth/sign-out-everywhere'] = () => json(403)
      await signOut('Sign out everywhere')
      await click('Sign out everywhere')
      await waitFor(() => expect(loadPage).toHaveBeenCalledWith('/sign-in?reason=everywhere_unconfirmed'))
    } // The warning page is not loaded here: it would use up a note that was left by mistake.
    if (when.startsWith('without')) {
      status = { signin_enabled: true, device_flow_enabled: false }
      for (const [, note] of KINDS) sessionStorage.setItem(note, '1')
    }
    for (const reason of ['everywhere', 'ended', ...(when.startsWith('without') ? ['unconfirmed', 'refused', 'unreachable', 'everywhere_unconfirmed'] : [])]) {
      await load(`/sign-in?reason=${reason}`)
      expect([reason, says(), screen.queryByRole('alert')]).toEqual([reason, [], null])
    }
  })

  // 'unconfirmed' comes from a page of an earlier version, or from a sign-out without a session.
  it.each(['everywhere_unconfirmed', 'unconfirmed', 'refused', 'unreachable'])('still warns when the factory does not answer the next page either: %s', async (reason) => {
    answers['auth/status'] = () => json(500)
    await load(`/sign-in?reason=${reason}`)
    expect(screen.getByText('Signed out here')).toBeVisible()
  })

  it.each(KINDS)('says "%s" once', async (title, _note, path) => {
    await confirmed(path)
    const address = vi.mocked(loadPage).mock.lastCall![0]!
    await load(address)
    expect(says()).toEqual([title])
    await load(address)
    expect(says()).toEqual([]) // Loaded again.
  })

  it.each(KINDS)('says nothing about a session that began later: %s', async (_title, _note, path) => {
    await confirmed(path)
    localStorage.setItem(REMEMBERED, BEN)
    await load('/sign-in')
    expect(says()).toEqual([])
    for (const reason of ['everywhere_unconfirmed', 'refused', 'unreachable']) {
      await load(`/sign-in?reason=${reason}`)
      expect(screen.queryByRole('alert')).toBeNull()
    }
    localStorage.removeItem(REMEMBERED)
    await load('/sign-in')
    expect(says()).toEqual([]) // The note is gone, also when it was not shown.
  })

  it.each(KINDS.flatMap(([title, note, path]) => ([['setItem', true], ['getItem', true], ['removeItem', true], ['removeItem', 'ignored']] as const).map((row) => [title, ...row, note, path] as const)))('does not say "%s" when the browser refuses the note: %s, %s', async (_title, method, how, note, path) => {
    refuse(method, (_area, key) => key === note && how)
    await confirmed(path)
    await load(vi.mocked(loadPage).mock.lastCall![0]!)
    expect([says(), screen.queryByRole('alert')]).toEqual([[], null])
  })

  it('a sign-out everywhere asks first, names what ends, and Cancel sends nothing', async () => {
    localStorage.setItem(REMEMBERED, ANA)
    await load()
    await signOut('Sign out everywhere')
    const question = await screen.findByRole('alertdialog', { name: 'Sign out everywhere?' })
    for (const ends of [/browsers/, /phones/, /terminal clients/, /Mail/, /open terminals/i, /Supervisors .*keep/]) expect(question).toHaveTextContent(ends)
    await click('Cancel')
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(screen.getByRole('button', { name: 'Sign out options' })).toHaveFocus()
    expect(calls.filter(({ path }) => path.startsWith('auth/sign-out'))).toEqual([])
    expect(localStorage.getItem(REMEMBERED)).toBe(ANA)
  })

  it.each([403, 200])('a factory without required sign-in keeps the one button, and says nothing more: %s', async (code) => {
    status = { signin_enabled: true, device_flow_enabled: false }
    sessionStorage.setItem(OWN.session, OLGA)
    await load()
    expect(await screen.findByRole('button', { name: 'Sign out' })).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Sign out options' })).toBeNull()
    answers['auth/sign-out'] = () => json(code)
    await click('Sign out')
    await waitFor(() => expect(isSigningOut()).toBe(false))
    expect([window.location.pathname + window.location.search, says(), screen.queryByRole('alert'), sessionStorage.length]).toEqual(['/sign-in', [], null, 0])
  })

  it.each([['Ben signs in in another tab', true], ['Back restores the page', false]])('a running sign-out ends before the page loads: %s', async (_name, signsIn) => {
    localStorage.setItem(REMEMBERED, 'ana-session')
    await load()
    let finish: (response: Response) => void = () => {}
    answers['auth/sign-out'] = () => new Promise((resolve) => { finish = resolve })
    await signOut()
    await waitFor(() => expect(calls.at(-1)).toEqual({ path: 'auth/sign-out', credential: 'ana-session' }))
    otherTab(signsIn ? 'ben-session' : null, signsIn ? undefined : new PageTransitionEvent('pageshow', { persisted: true }))
    expect(loadPage).not.toHaveBeenCalled()
    await act(async () => { finish(json(200)) })
    expect(loadPage).toHaveBeenCalledExactlyOnceWith('/sign-in')
    expect(localStorage.getItem(REMEMBERED)).toBe(signsIn ? 'ben-session' : null)
  })
})

describe('a page that must not send', () => {
  it.each([['403', () => json(403), OLGA], ['no answer', () => Promise.reject(new Error('down')), ANA], ['401', () => json(401, { detail: 'user_session_invalid' }), OLGA], ['403 before the status', () => json(403), OLGA], ['200 before the status', () => json(200), OLGA], ['200', () => json(200), OLGA], ['403 for every session', () => json(403), ANA], ['200 for every session', () => json(200), ANA]])('a blocked page only signs out, until the factory confirms it: %s', async (name, answer, who) => {
    const everywhere = name.endsWith('every session')
    const [path, item] = everywhere ? ['auth/sign-out-everywhere', 'Sign out everywhere'] : ['auth/sign-out', 'Sign out']
    ;(who === OLGA ? sessionStorage : localStorage).setItem(who === OLGA ? OWN.session : REMEMBERED, who)
    if (name.endsWith('status')) answers['auth/status'] = () => json(500)
    await load()
    refuse('removeItem', (_area, key) => !key.includes('actor'))
    answers[path] = answer
    if (name === '401') await act(async () => { answers.teams = answer; await apiFetch('teams') }) // This blocks the page. It does not say that the session has ended.
    await signOut(item)
    if (everywhere) await click(item) // The question.
    if (name.endsWith('status')) await waitFor(() => expect(isSigningOut()).toBe(false)).then(() => { delete answers['auth/status']; return act(() => requestAuthRefresh()) })
    if (!name.startsWith('200')) {
      const unconfirmed = everywhere
        ? /You asked to sign out everywhere\. The factory did not confirm it, so all your sessions, also this one, may still be valid/
        : /You asked to sign out\. The factory did not confirm it, so the session/
      expect(await screen.findByText(unconfirmed, {}, { timeout: 4_000 })).toBeVisible()
      act(() => { offerRemembered(false) }) // A status that the page had asked for before it was blocked.
      answers[path] = () => json(200)
      await click(item)
    }
    expect(await screen.findByText(everywhere ? 'The factory has ended all your sessions.' : 'The factory has ended your session.')).toBeVisible()
    expect(screen.queryByRole('button')).toBeNull()
    const asked = calls.filter((call) => call.path.startsWith('auth/sign-out'))
    expect([new Set(asked.map((call) => call.path)), new Set(asked.map(({ credential }) => credential)), loadsWhenRestored(), vi.mocked(loadPage).mock.calls]).toEqual([new Set([path]), new Set([who]), false, []])
    if (!everywhere) expect(sessionStorage.getItem('synthCityEndedSession')).toBeNull() // This page has said it, and it does not load another one.
  })

  const stops = { works: () => {}, blocked: () => { refuse('removeItem', (_area, key) => !key.includes('actor')); clearOperatorToken() }, 'about to load': stopSending }
  it.each((['works', 'blocked', 'about to load'] as const).flatMap((state) => (['Mail', 'attachment', 'terminal', 'without a credential'] as const).map((sender) => [state, sender] as const)))(
    'each sender looks right before it sends, also after it waited for a ticket: %s, %s', async (state, sender) => {
      sessionStorage.setItem(OWN.key, 'the-key')
      await load()
      const Socket = vi.fn(class { close() {} })
      vi.stubGlobal('WebSocket', Socket)
      vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
      vi.mocked(fetch).mockClear()
      const ticket = async () => { stops[state](); return json(200, { token: 'ticket' }) }
      if (sender !== 'without a credential' && sender !== 'terminal') vi.mocked(fetch).mockImplementationOnce(ticket)
      if (sender === 'Mail') await actorFetch('/mail').catch(() => undefined)
      if (sender === 'attachment') await deleteBridgeAttachment('pane', 1).catch(() => undefined)
      if (sender === 'without a credential') { stops[state](); await anonymousApiClient('auth/device/start').catch(() => undefined) }
      if (sender === 'terminal') {
        const ref = { current: document.createElement('div') }
        const { result } = renderHook(() => useTerminal(ref, ref))
        await act(async () => { result.current.attachTo({ onClose: () => {}, fetchTicket: async () => { stops[state](); return { token: 'ticket' } }, url: 'ws://factory.invalid/', noResize: true }); await turn() })
      }
      expect(vi.mocked(fetch).mock.calls.length + Socket.mock.calls.length).toBe((sender === 'Mail' || sender === 'attachment' ? 1 : 0) + (state === 'works' ? 1 : 0))
    })

  it('a sign-in that is answered after the page was blocked is not used, and its session is ended', async () => {
    sessionStorage.setItem(OWN.key, KEY)
    await load()
    vi.mocked(fetch).mockImplementationOnce(async () => { stops.blocked(); return json(200, { session_token: 'late-session' }) })
    await expect(anonymousApiClient('auth/web/start')).rejects.toThrow('Signing out.')
    expect(fetch).toHaveBeenLastCalledWith(expect.stringContaining('auth/sign-out'), expect.objectContaining({ keepalive: true }))
  })

  it.each([['own-session', 0], [null, 1]])('without the offer it reads the tab at each use, and a new offer decides again: %s', async (own, loads) => {
    if (own) sessionStorage.setItem(OWN.session, own)
    localStorage.setItem(REMEMBERED, 'ana-session')
    await load()
    status = { ...ON, remembered_sessions: false }
    await act(() => requestAuthRefresh())
    expect(getUserSession()).toBe(own)
    status = ON
    await act(() => requestAuthRefresh())
    expect(loadPage).toHaveBeenCalledTimes(loads)
  })

  // The last column is who the page is after a load by hand. The accepted limits: the earlier entry, or without a mark Ana.
  it.each((['after the offer', 'before the status, which then comes', 'before the status, and the page is loaded'] as const).flatMap((when) => (['session', 'key'] as const).flatMap((kind) => ([
    ['nothing', 'removeItem', 0, false, null], ['the removal', 'removeItem', 1, true, 'own'], ['the removal silently', 'removeItem', 2, true, 'own'], ['the first mark', 'setItem', 1, false, null], ['both marks', 'setItem', 2, true, ANA], ['every read', 'getItem', Infinity, true, null],
  ] as const).map((row) => [when, kind, ...row] as const))))('%s: an own %s ends, and the browser refuses %s', async (when, kind, what, method, times, blocks, byHand) => {
    localStorage.setItem(REMEMBERED, ANA)
    sessionStorage.setItem(OWN[kind], kind === 'key' ? KEY : OLGA)
    let answerStatus: (response: Response) => void = () => {}
    if (when !== 'after the offer') answers['auth/status'] = () => new Promise((resolve) => { answerStatus = resolve })
    await load()
    let left: number = times
    refuse(method, (_area, key) => !key.includes('actor') && left-- > 0 && (what.endsWith('silently') ? 'ignored' : true))
    act(() => { if (kind === 'key') clearOperatorToken(); else void clearUserSession() })
    expect(isBlocked()).toBe(blocks && when === 'after the offer')
    answers = {}
    if (when.endsWith('comes')) await act(async () => { answerStatus(json(200, ON)) })
    if (when.endsWith('comes')) expect([isBlocked(), getUserSession(), getOperatorToken()]).toEqual([blocks, null, null])
    left = 0
    await load()
    expect(getUserSession() ?? getOperatorToken()).toBe(byHand === 'own' ? sessionStorage.getItem(OWN[kind]) ?? 'gone' : byHand)
  })

  // The header still offers the sign-out, because the page has read its session before.
  it.each<[string, number, number, Who[], Who[]]>([['500', 1, 500, [OLGA], [null, '1']], ['500', 3, 500, [OLGA], [null, '1']], ['500, and the session is gone', 0, 500, [], [null, null]], ['no offer, so as before', 1, 200, [], [OLGA, null]]])('a sign-out after the status %s; the browser refuses read %s', async (_name, refused, code, revoked, left) => {
    sessionStorage.setItem(OWN.session, OLGA)
    answers['auth/status'] = () => json(code, { ...ON, remembered_sessions: false })
    await load()
    if (!refused) sessionStorage.removeItem(OWN.session)
    let reads = 0
    refuse('getItem', (_area, key) => key === OWN.session && ++reads === refused)
    await click('Sign out')
    await waitFor(() => expect(isSigningOut()).toBe(false))
    expect([calls.filter(({ path }) => path === 'auth/sign-out').map(({ credential }) => credential), sessionStorage.getItem(OWN.session), sessionStorage.getItem(OWN.ask)]).toEqual([revoked, ...left])
  })

  it.each([null, BEN])('does not say "signed out" when it could never read its session; it can still revoke one that it has stored itself: %s', async (stored) => {
    refuse('getItem', (_area, key) => key === OWN.session)
    answers['auth/status'] = () => json(500)
    await load('/sign-in?reason=signed_out')
    expect(screen.getByText(/The browser did not let this page read .* that session may still be valid\./)).toBeVisible()
    expect(screen.queryByText("You've been signed out")).toBeNull()
    if (stored) act(() => finishSignin(stored, '/teams', vi.fn()))
    answers = {}
    await act(() => requestAuthRefresh())
    expect([isBlocked(), screen.queryAllByText(/that session may still be valid\./).length]).toEqual([true, stored ? 0 : 1])
    if (stored) await click('Sign out').then(() => waitFor(() => expect(calls.at(-1)).toEqual({ path: 'auth/sign-out', credential: stored })))
  })

  it.each<[string, boolean, () => unknown]>([
    ['reads it', false, () => { setUserSession(BEN); getUserSession() }],
    ['stores it, and the browser then refuses every read', true, () => { refuse('getItem', (_area, key) => key === OWN.session); setUserSession(BEN); offerRemembered(true) }],
    ['finds it with the offer, after one refused read', true, () => {
      let reads = 0
      refuse('getItem', (_area, key) => key === OWN.session && ++reads === 1)
      sessionStorage.setItem(OWN.session, BEN)
      getUserSession()
      offerRemembered(true)
    }],
  ])('the answer to a sign-out does not count for the next session, when the page %s', (_how, blocks, next) => {
    resetAuthState()
    sessionAnswered(OLGA, true, true)
    next()
    expect([isBlocked(), signOutEnded(), askedEverywhere(), sessionToRevoke()]).toEqual([blocks, undefined, false, BEN])
  })

  it('a blocked page does not give the answer about the session before, and can end the new one', async () => {
    sessionStorage.setItem(OWN.session, OLGA)
    answers['auth/status'] = () => json(500)
    await load()
    await click('Sign out')
    await waitFor(() => expect(signOutEnded()).toBe(true))
    refuse('getItem', (_area, key) => key === OWN.session)
    act(() => finishSignin(BEN, '/teams', vi.fn()))
    answers = {}
    await act(() => requestAuthRefresh())
    expect([isBlocked(), screen.queryByText('The factory has ended your session.')]).toEqual([true, null])
    await click('Sign out')
    expect(await screen.findByText('The factory has ended your session.')).toBeVisible()
    expect(calls.filter(({ path }) => path === 'auth/sign-out').map(({ credential }) => credential)).toEqual([OLGA, BEN])
  })

  it('blocks when the old name of the key could not be converted', async () => {
    vi.resetModules()
    const fresh = await import('../src/lib/pageCredential')
    sessionStorage.setItem('claude-deck.agent-teams.operator-token', 'the-key')
    refuse('setItem', (_area, key) => key !== OWN.ask)
    fresh.offerRemembered(true)
    expect(fresh.isBlocked()).toBe(true)
    fresh.resetPage()
    fresh.clearKey() // Before the first status: it cannot be read, so it counts as held.
    expect(sessionStorage.getItem(OWN.ask)).toBe('1')
  })

  it.each([[ANA, null], [BEN, BEN]])('blocks when another tab holds the lock for five seconds; what was stored until then is compared: %s', async (stored, left) => {
    const release = holdLock()
    localStorage.setItem(REMEMBERED, ANA)
    await load()
    await click('Sign out options')
    vi.useFakeTimers()
    screen.getByRole('menuitem', { name: 'Sign out' }).click()
    await act(() => vi.advanceTimersByTimeAsync(4_900))
    expect([isBlocked(), getUserSession(), localStorage.getItem(REMEMBERED)]).toEqual([false, null, ANA])
    await act(() => vi.advanceTimersByTimeAsync(100))
    expect(isBlocked()).toBe(true)
    localStorage.setItem(REMEMBERED, stored)
    release()
    await act(() => vi.advanceTimersByTimeAsync(0))
    expect([localStorage.getItem(REMEMBERED), vi.mocked(loadPage).mock.calls]).toEqual([left, []])
  })

  it('one place in the app stores a session for all tabs, and both ways to sign in pass the choice on', () => {
    const sources = import.meta.glob<string>('../src/**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true })
    const naming = Object.keys(sources).filter((file) => !file.includes('.test.') && /rememberedSession\b|synthCityRememberedSession/.test(sources[file]))
    expect(naming).toEqual(['../src/lib/browserStorageMigration.ts', '../src/lib/pageCredential.ts'])
    expect(sources[naming[1]].match(/localStorage\.setItem|localStorage\[/g)).toHaveLength(1)
    const signins = Object.keys(sources).flatMap((file) => sources[file].match(/(?<!function )finishSignin\(.*/g) ?? [])
    expect(signins).toHaveLength(2)
    for (const signin of signins) expect(signin).toMatch(/, remember, /)
  })
})

const finishes = (session: string) => finishSignin(session, '/teams', vi.fn(), true)
const revoked = () => calls.filter(({ path }) => path === 'auth/sign-out').map(({ credential }) => credential)
const stored = () => [localStorage.getItem(REMEMBERED), ...Object.values(OWN).map((name) => sessionStorage.getItem(name))]

describe('a sign-in for all tabs', () => {
  it('replaces the remembered session and what this tab had, and the page loads as the new person', async () => {
    localStorage.setItem(REMEMBERED, ANA)
    sessionStorage.setItem(OWN.session, OLGA); sessionStorage.setItem(OWN.key, KEY)
    await load()
    await act(async () => { await finishes(BEN) })
    expect([getUserSession(), stored(), vi.mocked(loadPage).mock.calls, revoked()]).toEqual([BEN, [BEN, null, null, null], [['/teams']], []])
    await follow()
    await signedInAs('ben')
  })

  it('without the offer it is a sign-in for this tab, as before', async () => {
    status = { signin_enabled: true, device_flow_enabled: false }
    await load()
    const navigate = vi.fn()
    act(() => { void finishSignin(BEN, '/teams', navigate, true) })
    expect([stored(), vi.mocked(loadPage).mock.calls, navigate.mock.calls]).toEqual([[null, BEN, null, null], [], [['/teams', { replace: true }]]])
  })

  const later: Record<string, () => unknown> = {
    'a sign-out': () => endSession(),
    'a page that is blocked': () => { refuse('getItem', (_area, key) => key === REMEMBERED); window.dispatchEvent(new Event('storage')) },
    'a page that loads again': stopSending,
    'a sign-in for this tab': () => setUserSession('later'),
    'a key': () => setOperatorToken(NEW),
    'a forgotten key': clearOperatorToken,
    'a sign-in elsewhere': () => otherTab('ben-newer'),
  }
  it.each(Object.keys(later))('that waits for the lock ends at once after %s, and changes nothing', async (what) => {
    const release = holdLock()
    if (/elsewhere|blocked/.test(what)) localStorage.setItem(REMEMBERED, ANA)
    else sessionStorage.setItem(what.endsWith('key') ? OWN.key : OWN.session, OLGA)
    await load()
    const before = stored()
    const signin = finishes(BEN)
    await act(turn)
    expect([stored(), revoked()]).toEqual([before, []])
    await act(async () => { void later[what](); await turn() })
    await signin
    expect(vi.mocked(fetch).mock.calls.filter(([, init]) => init?.keepalive)).toHaveLength(1)
    expect([revoked().includes(BEN), isBlocked()]).toEqual([true, what.endsWith('blocked')])
    release()
    await act(turn)
    vi.restoreAllMocks()
    expect(stored()).not.toContain(BEN)
  })

  it.each<[string, () => unknown]>([['has stopped', stopSending], ['signs out', () => endSession()], ['is blocked', () => { refuse('getItem', (_area, key) => key === OWN.session); setOperatorToken(NEW) }]])('is not used and does not wait when the page already %s', async (_what, stop) => {
    holdLock()
    sessionStorage.setItem(OWN.session, OLGA)
    await load()
    let answer = () => {}
    answers['auth/sign-out'] = () => new Promise((resolve) => { answer = () => resolve(json(200)) })
    const stopping = stop()
    await act(async () => { await finishes(BEN) })
    expect(revoked()).toContain(BEN)
    delete answers['auth/sign-out']
    await act(async () => { answer(); await stopping }) // Its second try would reach the next test.
  })

  it('that waits is replaced by a second one, and an answer to an older request does not end it', async () => {
    const release = holdLock()
    sessionStorage.setItem(OWN.session, OLGA)
    await load()
    const [first, second] = [finishes('first'), finishes(BEN)]
    answers.teams = () => json(401, { detail: 'user_session_invalid' })
    await act(async () => { await apiFetch('teams') })
    expect(revoked()).toEqual(['first'])
    release()
    await act(async () => { await Promise.all([first, second]) })
    expect([stored(), revoked(), vi.mocked(loadPage).mock.calls]).toEqual([[BEN, null, null, null], ['first'], [['/teams']]])
  })

  it('looks again when it gets the lock, and sends nothing from then on', async () => {
    let grant = () => {}
    const request = (_name: string, _options: unknown, work: () => unknown) => new Promise((done) => { grant = () => { const kept = work(); setTimeout(done, 5, kept) } })
    vi.stubGlobal('navigator', Object.create(navigator, { locks: { value: { request } } })) // It does not know signals.
    await load()
    const unused = finishes('first')
    cancelRemember()
    grant()
    await act(async () => { await unused })
    expect([stored(), revoked(), isBlocked()]).toEqual([[null, null, null, null], ['first'], false])
    const signin = finishes(BEN)
    grant()
    await expect(apiFetch('teams')).rejects.toThrow('Signing out.')
    await act(async () => { await signin })
    expect(loadPage).toHaveBeenCalledExactlyOnceWith('/teams')
  })

  it.each(['refuses the write', 'ignores the write', 'could not be read', 'refuses the lock'])('is for this tab, and says so, when the browser %s', async (what) => {
    if (what !== 'could not be read') localStorage.setItem(REMEMBERED, ANA)
    sessionStorage.setItem(what === 'could not be read' ? OWN.ask : OWN.key, KEY)
    if (what === 'could not be read') { sessionStorage.clear(); refuse('getItem', (area, key) => area === localStorage && key === REMEMBERED) }
    if (what === 'refuses the lock') vi.stubGlobal('navigator', Object.create(navigator, { locks: { value: { request: () => Promise.reject(new DOMException('no', 'SecurityError')) } } }))
    await load()
    if (what.endsWith('the write')) refuse('setItem', (area, key) => area === localStorage && key === REMEMBERED && (what.startsWith('ignores') ? 'ignored' : true))
    await act(async () => { await finishes(BEN) })
    expect(await screen.findByRole('heading', { name: 'Signed in for this tab only' })).toBeVisible()
    expect([sessionStorage.getItem(OWN.session), sessionStorage.getItem(OWN.key), revoked(), vi.mocked(loadPage).mock.calls]).toEqual([BEN, null, [], []])
    await expect(apiFetch('teams')).rejects.toThrow('Signing out.')
    await click('Continue')
    expect(loadPage).toHaveBeenCalledExactlyOnceWith('/teams')
    vi.restoreAllMocks()
    expect(localStorage.getItem(REMEMBERED)).toBe(what === 'could not be read' ? null : ANA)
    await follow()
    await signedInAs('ben')
  })

  // Ana's session is in the browser. Each row: what is refused, who is remembered then, and who the page is after a load by hand.
  it.each<[string, Parameters<typeof refuse>[0], (area: Storage, key: string, nth: number) => boolean, Who, Who]>([
    ['the first mark: written again', 'setItem', (_area, key, nth) => key === OWN.ask && nth === 1, BEN, BEN],
    ['both marks: the accepted limit', 'setItem', (_area, key) => key === OWN.ask, ANA, ANA],
    ['the removal of its own session', 'removeItem', (_area, key) => key === OWN.session, ANA, OLGA],
    ['the read-back of this tab', 'getItem', (_area, key, nth) => key === OWN.session && nth === 1, ANA, null],
    ['the read-back of the new session', 'getItem', (_area, key, nth) => key === REMEMBERED && nth === 1, null, null],
    ['the removal of the mark', 'removeItem', (_area, key) => key === OWN.ask, null, null],
    ['the read-back of the mark at the end', 'getItem', (_area, key, nth) => key === OWN.ask && nth === 3, null, null],
  ])('never becomes the earlier person by itself when the browser refuses %s', async (what, method, refuses, remembers, byHand) => {
    localStorage.setItem(REMEMBERED, ANA)
    sessionStorage.setItem(OWN.session, OLGA)
    await load()
    sessionAnswered('earlier', true)
    const times: Record<string, number> = {}
    refuse(method, (area, key) => refuses(area, key, times[key] = (times[key] ?? 0) + 1))
    await act(async () => { await finishes(BEN) })
    const goesOn = remembers === BEN
    expect([isBlocked(), revoked(), vi.mocked(loadPage).mock.calls.length]).toEqual([!goesOn, goesOn ? [] : [BEN], goesOn ? 1 : 0])
    expect(localStorage.getItem(REMEMBERED)).toBe(remembers)
    if (!goesOn) {
      expect(screen.queryByText('The factory has ended your session.')).toBeNull()
      await click('Sign out') // For the new session, whose first revocation nobody has confirmed.
      expect(await screen.findByText('The factory has ended your session.')).toBeVisible()
      expect(revoked()).toEqual([BEN, BEN])
    }
    vi.restoreAllMocks()
    await load()
    expect([what, getUserSession()]).toEqual([what, byHand])
  })

  it.each([OWN.session, OWN.key, null])('a page that stops after a refused lock can end the new session, and says nothing about an earlier one: %s', async (own) => {
    if (own) sessionStorage.setItem(own, OLGA)
    vi.stubGlobal('navigator', Object.create(navigator, { locks: { value: { request: () => Promise.reject(new DOMException('no', 'SecurityError')) } } }))
    await load()
    sessionAnswered('earlier', true)
    refuse('setItem', (_area, key) => key === OWN.session)
    await act(async () => { await finishes(BEN) })
    expect([isBlocked(), screen.queryByText('The factory has ended your session.')]).toEqual([true, null])
    await click('Sign out')
    await waitFor(() => expect(revoked()).toEqual([BEN, BEN]))
  })

  it('leaves the session that another tab stored meanwhile', async () => {
    await load()
    refuse('getItem', (_area, key) => {
      if (key !== REMEMBERED || localStorage[REMEMBERED] !== BEN) return false
      localStorage.setItem(REMEMBERED, 'ben-newer')
      return true
    })
    await act(async () => { await finishes(BEN) })
    expect([isBlocked(), localStorage.getItem(REMEMBERED), revoked()]).toEqual([true, 'ben-newer', [BEN]])
  })
})

const LOCAL_BOX = { name: 'Keep me signed in on this computer' }
const form = () => document.querySelector('form')!
const boxes = () => ({ code: within(form()).queryByRole('checkbox', LOCAL_BOX), GitHub: screen.queryAllByRole('checkbox', LOCAL_BOX).find((box) => !form()?.contains(box)) ?? null })
const sent = (path: string) => vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith(path)).map(([, init]) => JSON.parse(String(init!.body)))
const NEWCOMER = { session_token: BEN, user: { user_id: 2 } }
/** An answer that comes when the test says so. */
function later(path: string, body: unknown = NEWCOMER, code = 200) {
  let answer = () => {}
  answers[path] = () => new Promise((done) => { answer = () => done(json(code, body)) })
  return async () => { await act(async () => { answer(); await turn() }) }
}
const [CODE_WAY, GITHUB_WAY] = ['auth/local/complete', 'auth/github/web/complete']
async function signInWithCode() {
  await userEvent.type(await screen.findByLabelText('Code or link'), 'the-code')
  await userEvent.click(within(form()).getByRole('button', { name: 'Sign in' }))
}
/** Click "Sign in with GitHub" and come back from there, as the browser does. */
async function comeBackFromGitHub() {
  answers['auth/github/web/start'] = () => new Promise(() => {})
  await click('Sign in with GitHub')
  await waitFor(() => expect(sent('web/start')).toHaveLength(1))
  const { nonce, challenge } = JSON.parse(sessionStorage.getItem('synthCitySigninPending')!)
  const state = `${base64url(new TextEncoder().encode(`${nonce}|${challenge}|4102444800`))}.signature`
  await load(`/auth/callback?code=the-code&state=${state}`)
}
const goTo = (path: string) => act(() => { window.history.pushState({}, '', path); window.dispatchEvent(new PopStateEvent('popstate')) })

describe('the box "Keep me signed in on this computer"', () => {
  it.each([[false, true], [true, false]])('on the development server (%s) it starts ticked for a code: %s, and never for GitHub', async (dev, ticked) => {
    vi.stubEnv('DEV', dev)
    await load('/sign-in')
    expect(boxes().code!.getAttribute('aria-checked')).toBe(String(ticked))
    expect(boxes().GitHub!.getAttribute('aria-checked')).toBe('false')
    expect(screen.getAllByText('Use this only on your own computer.')).toHaveLength(2)
  })

  it('is not there, and nothing is sent, when the factory does not offer it', async () => {
    vi.stubEnv('DEV', false)
    status = { ...ON, remembered_sessions: undefined }
    answers[CODE_WAY] = () => json(200, NEWCOMER)
    await load('/sign-in?returnTo=%2Fteams')
    expect(boxes()).toEqual({ code: null, GitHub: null })
    await signInWithCode()
    await signedInAs('ben')
    expect([sent(CODE_WAY), stored()]).toEqual([[{ code: 'the-code', client: 'browser' }], [null, BEN, null, null]])
  })

  it.each([true, false])('decides who keeps the session of a code: ticked %s', async (ticked) => {
    vi.stubEnv('DEV', false)
    sessionStorage.setItem(OWN.key, KEY)
    answers[CODE_WAY] = () => json(200, NEWCOMER)
    await load('/sign-in?returnTo=%2Fteams')
    if (!ticked) await userEvent.click(boxes().code!)
    await signInWithCode()
    await waitFor(() => expect(vi.mocked(loadPage).mock.calls).toEqual([['/teams']]))
    expect(sent(CODE_WAY)).toEqual([{ code: 'the-code', client: 'browser', ...(ticked && { remember: true }) }])
    expect(stored()).toEqual(ticked ? [BEN, null, null, null] : [null, BEN, null, '1'])
    expect(JSON.stringify({ ...localStorage })).not.toMatch(/the-key|mail-token|the-code/)
  })

  it.each([true, false])('is remembered on the way to GitHub and back: ticked %s', async (ticked) => {
    await load('/sign-in?returnTo=%2Fteams')
    if (ticked) await userEvent.click(boxes().GitHub!)
    answers[GITHUB_WAY] = () => json(200, NEWCOMER)
    const statusCame = later('auth/status', ON)
    await comeBackFromGitHub()
    // With the tick the page first has to know whether the factory keeps people signed in.
    expect([sent(GITHUB_WAY).length, stored()]).toEqual(ticked ? [0, [null, null, null, null]] : [1, [null, BEN, null, null]])
    await statusCame()
    await waitFor(() => expect(sent(GITHUB_WAY).map(({ remember }) => remember)).toEqual([ticked ? true : undefined]))
    await waitFor(() => expect(stored()).toEqual(ticked ? [BEN, null, null, null] : [null, BEN, null, null]))
    expect(vi.mocked(loadPage).mock.calls).toEqual(ticked ? [['/teams']] : [])
  })

  it('is given up after five seconds without a status, and the sign-in goes on for this tab', async () => {
    await load('/sign-in?returnTo=%2Fteams')
    await userEvent.click(boxes().GitHub!)
    answers[GITHUB_WAY] = () => json(200, NEWCOMER)
    later('auth/status')
    vi.useFakeTimers({ shouldAdvanceTime: true })
    await comeBackFromGitHub()
    await act(() => vi.advanceTimersByTimeAsync(4_000))
    expect(sent(GITHUB_WAY)).toEqual([])
    await act(() => vi.advanceTimersByTimeAsync(1_100))
    expect([sent(GITHUB_WAY).map(({ remember }) => remember), stored()]).toEqual([[undefined], [null, BEN, null, null]])
  })

  it.each([['fails', 500, ON], ['no longer offers it', 200, { ...ON, remembered_sessions: undefined }]])('is not used after GitHub when the status %s', async (_what, code, body) => {
    await load('/sign-in?returnTo=%2Fteams')
    await userEvent.click(boxes().GitHub!)
    answers[GITHUB_WAY] = () => json(200, NEWCOMER)
    answers['auth/status'] = () => json(code, body)
    await comeBackFromGitHub()
    await waitFor(() => expect(stored()).toEqual([null, BEN, null, null]))
    expect(sent(GITHUB_WAY)[0]).not.toHaveProperty('remember')
  })

  it('says that the sign-in is for this tab when the browser refuses to keep it', async () => {
    vi.stubEnv('DEV', false)
    answers[CODE_WAY] = () => json(200, NEWCOMER)
    await load('/sign-in')
    refuse('setItem', (area, key) => area === localStorage && key === REMEMBERED)
    await signInWithCode()
    expect(await screen.findByRole('heading', { name: 'Signed in for this tab only' })).toBeVisible()
    expect([sessionStorage.getItem(OWN.session), revoked()]).toEqual([BEN, []])
  })
})

describe('a sign-in with the box that is not wanted any more', () => {
  const choices: Record<string, () => unknown> = {
    'forgets the key': () => click('Forget key'),
    'uses the emergency key': async () => {
      await click('Use the emergency key')
      await userEvent.type(screen.getByLabelText(/^Director key/, { selector: 'input' }), NEW)
      await click('Use key')
    },
    'goes to GitHub': () => { answers['auth/github/web/start'] = () => new Promise(() => {}); return click('Sign in with GitHub') },
    'continues as Ana': () => click('Continue as ana'),
    'leaves the page': () => goTo('/teams'),
    'closes or reloads the page': () => act(async () => { window.dispatchEvent(new Event('pagehide')); await turn() }),
  }
  it.each(Object.keys(choices).flatMap((what) => (['is not answered', 'waits for the lock'] as const).map((when) => [what, when] as const))
    // The page never learns a session that is answered after it has gone: a limit of the browser.
    .filter(([what, when]) => !what.startsWith('closes') || when !== 'is not answered'))('ends at the factory when the person %s while it %s', async (what, when) => {
    vi.stubEnv('DEV', false)
    const release = holdLock()
    if (what.startsWith('continues')) { localStorage.setItem(REMEMBERED, ANA); sessionStorage.setItem(OWN.ask, '1') } else sessionStorage.setItem(OWN.key, KEY)
    await load('/sign-in?returnTo=%2Fteams')
    const answer = later(CODE_WAY)
    await signInWithCode()
    if (when === 'waits for the lock') await answer()
    expect(revoked()).toEqual([])
    await choices[what]()
    await act(turn)
    if (when === 'is not answered') {
      expect([revoked(), vi.mocked(loadPage).mock.calls]).toEqual([[], []])
      await answer()
    }
    await waitFor(() => expect(revoked()).toEqual([BEN]))
    release()
    await act(turn)
    expect(stored()).not.toContain(BEN)
    if (/emergency|continues/.test(what)) await waitFor(() => expect(vi.mocked(loadPage).mock.calls).toEqual([['/teams']]))
  })

  it.each([['code', '/sign-in?returnTo=%2Fteams'], ['GitHub', '/auth/callback']])('is ended before the page follows another tab: %s', async (way, address) => {
    vi.stubEnv('DEV', false)
    await load('/sign-in?returnTo=%2Fteams')
    if (way === 'GitHub') await userEvent.click(boxes().GitHub!)
    const answer = later(way === 'GitHub' ? GITHUB_WAY : CODE_WAY, { session_token: 'late', user: { user_id: 3 } })
    if (way === 'GitHub') await comeBackFromGitHub()
    else await signInWithCode()
    expect(window.location.href).toContain(address)
    otherTab(ANA)
    await act(turn)
    await expect(apiFetch('teams')).rejects.toThrow('Signing out.')
    expect([revoked(), vi.mocked(loadPage).mock.calls]).toEqual([[], []])
    await answer()
    await waitFor(() => expect(loadPage).toHaveBeenCalledOnce())
    expect([revoked(), stored()]).toEqual([['late'], [ANA, null, null, null]])
    if (way === 'GitHub') expect(window.location.search).toBe('?error=github_state_invalid&returnTo=%2Fteams')
  })

  it.each(['keeps', 'refuses to keep'])('is ended before a second one loads the page, when the browser %s that one', async (what) => {
    vi.stubEnv('DEV', false)
    sessionStorage.setItem(OWN.key, KEY)
    await load('/sign-in?returnTo=%2Fteams')
    if (what.startsWith('refuses')) refuse('setItem', (area, key) => area === localStorage && key === REMEMBERED)
    const answer = later(CODE_WAY, { session_token: 'late' })
    await signInWithCode()
    await click('Forget key')
    answers[CODE_WAY] = () => json(200, NEWCOMER)
    await signInWithCode()
    if (what.startsWith('refuses')) await click('Continue')
    await act(turn)
    expect([revoked(), vi.mocked(loadPage).mock.calls]).toEqual([[], []])
    await answer()
    await waitFor(() => expect(vi.mocked(loadPage).mock.calls).toEqual([['/teams']]))
    expect([revoked(), getUserSession()]).toEqual([['late'], BEN])
  })

  it('is ended before the page goes to GitHub', async () => {
    const assign = vi.fn()
    await load('/sign-in?returnTo=%2Fteams')
    const answer = later(CODE_WAY)
    await signInWithCode()
    vi.stubGlobal('location', { ...window.location, assign })
    answers['auth/github/web/start'] = () => json(200, { authorize_url: 'https://github.test/authorize' })
    await click('Sign in with GitHub')
    await waitFor(() => expect(sent('web/start')).toHaveLength(1))
    await act(turn)
    expect([revoked(), assign.mock.calls]).toEqual([[], []])
    await answer()
    await waitFor(() => expect(assign).toHaveBeenCalledExactlyOnceWith('https://github.test/authorize'))
    expect(revoked()).toEqual([BEN])
  })

  it.each<[string, () => unknown]>([
    ['another tab changes the person', () => otherTab(ANA)],
    ['this tab signs in for all tabs', () => act(async () => { await finishSignin(ANA, '/teams', vi.fn(), true, 1) })],
    ['this tab goes on as a new person', () => act(() => goAsNewPerson('/teams', vi.fn()))],
  ])('closes the page of the person before without waiting for the load, when %s', async (_what, change) => {
    // A factory that hangs keeps the load waiting, and the browser keeps the old page until then.
    localStorage.setItem(REMEMBERED, BEN)
    await load()
    await signedInAs('ben')
    await change()
    expect(loadPage).toHaveBeenCalledOnce()
    expect(screen.queryByRole('group')).toBeNull()
  })

  it('closes the page of the person before at once, with its terminals, and only then waits', async () => {
    localStorage.setItem(REMEMBERED, BEN)
    await load('/sign-in?returnTo=%2Fteams')
    const answer = later(CODE_WAY, { session_token: 'late' })
    await signInWithCode()
    goTo('/teams')
    await signedInAs('ben')
    otherTab(ANA)
    expect(screen.queryByRole('group')).toBeNull()
    expect([revoked(), vi.mocked(loadPage).mock.calls]).toEqual([[], []])
    await answer()
    await waitFor(() => expect(loadPage).toHaveBeenCalledOnce())
    expect(revoked()).toEqual(['late'])
  })

  it('does not hold the page for longer than five seconds', async () => {
    await load('/sign-in?returnTo=%2Fteams')
    later(CODE_WAY)
    await signInWithCode()
    vi.useFakeTimers()
    otherTab(ANA)
    await act(() => vi.advanceTimersByTimeAsync(4_900))
    expect(loadPage).not.toHaveBeenCalled()
    await act(() => vi.advanceTimersByTimeAsync(200))
    expect(vi.mocked(loadPage).mock.calls).toEqual([['/teams']])
  })

  it.each([[true, 2], [false, 1]])('is ended with one more try after a cancelled code, only with the box: %s', async (ticked, tries) => {
    vi.stubEnv('DEV', !ticked)
    sessionStorage.setItem(OWN.key, KEY)
    await load('/sign-in')
    const answer = later(CODE_WAY)
    await signInWithCode()
    await click('Forget key')
    answers['auth/sign-out'] = () => json(500)
    vi.useFakeTimers({ shouldAdvanceTime: true })
    await answer()
    await act(() => vi.advanceTimersByTimeAsync(3_000))
    expect(revoked()).toEqual(Array(tries).fill(BEN))
  })

  it.each([['the factory fails', 500, 2], ['the network fails', 0, 2], ['the factory refuses', 403, 1], ['the page loads again', 500, 1]])('is ended with one more try only while the page is there: %s', async (what, code, tries) => {
    holdLock()
    await load('/sign-in')
    const signin = finishes(BEN)
    answers['auth/sign-out'] = () => code ? json(code) : Promise.reject(new TypeError('no network'))
    vi.useFakeTimers()
    cancelRemember()
    await act(async () => { await signin })
    if (what.startsWith('the page')) stopSending()
    expect(revoked()).toEqual([BEN])
    await act(() => vi.advanceTimersByTimeAsync(20_000))
    expect(revoked()).toEqual(Array(tries).fill(BEN))
  })
})

describe('the recent pages of the person before', () => {
  const RECENT = PRODUCT_STORAGE_KEYS.navRecent
  it.each<[string, () => unknown, number | undefined, object, boolean]>([
    ['another person', () => localStorage.setItem(REMEMBERED, ANA), 1, ON, true],
    ['the same person', () => localStorage.setItem(REMEMBERED, ANA), 2, ON, false],
    ['somebody whose name did not come', () => localStorage.setItem(REMEMBERED, ANA), undefined, ON, true],
    ['somebody whom this tab only asks about', () => { localStorage.setItem(REMEMBERED, ANA); sessionStorage.setItem(OWN.ask, '1') }, 1, ON, true],
    ['nobody', () => undefined, 1, ON, false],
    ['another person, without the offer', () => sessionStorage.setItem(OWN.session, OLGA), 1, { ...ON, remembered_sessions: undefined }, false],
  ])('are cleared after a sign-in over %s', async (_who, before, userId, offers, cleared) => {
    for (const ticked of [true, false]) {
      sessionStorage.clear(); localStorage.clear()
      before()
      localStorage.setItem(RECENT, '["/teams"]')
      status = offers
      answers['auth/me'] = () => userId ? json(200, { user_id: userId, github_login: 'ana', display_name: '', role: 'member' }) : json(500)
      await load('/sign-in')
      await act(async () => { await finishSignin(BEN, '/work', vi.fn(), ticked, 2) })
      expect([ticked, localStorage.getItem(RECENT)]).toEqual([ticked, cleared ? null : '["/teams"]'])
    }
  })

  // The status of the page that comes back from GitHub, without a tick. OFFERED: required sign-in. OFF: GitHub sign-in, but nothing required.
  const OFFERS = { OFFERED: ON, OFF: { ...ON, remembered_sessions: undefined } }
  const nobody = () => undefined
  const own = () => sessionStorage.setItem(OWN.session, OLGA)
  const remembered = () => { localStorage.setItem(REMEMBERED, ANA); sessionStorage.setItem(OWN.ask, '1') }
  const asked = () => sessionStorage.setItem(OWN.ask, '1')
  const everywhere = () => { sessionStorage.removeItem(OWN.ask); localStorage.setItem(REMEMBERED, ANA) }
  it.each<[string, number, keyof typeof OFFERS, string, () => unknown, boolean]>([
    ['comes late', 200, 'OFFERED', 'a remembered person', remembered, true],
    ['comes late', 200, 'OFFERED', 'an own session', own, true],
    ['comes late', 200, 'OFFERED', 'nobody', nobody, false],
    ['comes late', 200, 'OFF', 'an own session', own, false],
    ['comes late', 200, 'OFF', 'an old remembered person', remembered, false],
    ['fails', 500, 'OFF', 'an own session', own, false],
    ['fails', 500, 'OFF', 'nobody', nobody, false],
    ['fails', 500, 'OFFERED', 'a remembered person', remembered, true],
    ['never comes', 0, 'OFF', 'an own session', own, false],
    ['never comes', 0, 'OFF', 'nobody', nobody, false],
    ['never comes', 0, 'OFFERED', 'a remembered person', remembered, true],
    ['never comes', 0, 'OFFERED', 'only the mark', asked, true],
    ['never comes', 0, 'OFFERED', 'a person signed in for all tabs', everywhere, true],
    ['comes late', 200, 'OFFERED', 'a person signed in for all tabs', everywhere, true],
  ])('do not hold up a person who comes back from GitHub, when the status %s (%i, %s) after %s', async (_when, code, offers, _who, before, cleared) => {
    const body = status = OFFERS[offers]
    await load('/sign-in?returnTo=%2Fteams')
    before()
    localStorage.setItem(RECENT, '["/teams"]')
    answers[GITHUB_WAY] = () => json(200, NEWCOMER)
    const statusCame = later('auth/status', body, code || 200)
    vi.useFakeTimers({ shouldAdvanceTime: true })
    await comeBackFromGitHub()
    expect([sessionStorage.getItem(OWN.session), window.location.pathname, localStorage.getItem(RECENT)]).toEqual([BEN, '/teams', '["/teams"]'])
    if (code) { delete answers['auth/status']; if (code === 500) answers['auth/status'] = () => json(500); await statusCame() }
    else await act(() => vi.advanceTimersByTimeAsync(5_100))
    await act(turn)
    expect(localStorage.getItem(RECENT)).toBe(cleared ? null : '["/teams"]')
  })

  it('stay when the new session was not taken', async () => {
    localStorage.setItem(REMEMBERED, ANA); localStorage.setItem(RECENT, '["/teams"]')
    holdLock()
    await load('/sign-in')
    const signin = finishSignin(BEN, '/work', vi.fn(), true, 2)
    cancelRemember()
    await act(async () => { await signin })
    expect(localStorage.getItem(RECENT)).toBe('["/teams"]')
  })
})

// #3004: the factory ends a session and the lists stay in the browser, so they say whose they are.
describe('whose the recent pages are', () => {
  const [RECENT, OWNER] = [PRODUCT_STORAGE_KEYS.navRecent, PRODUCT_STORAGE_KEYS.navOwner]
  const person = (user_id: number) => ({ user_id, github_login: user_id === 1 ? 'ana' : 'ben', display_name: '', role: 'member', credential: 'session' })
  const me = (user_id: number) => () => json(200, person(user_id))
  const lists = () => [localStorage.getItem(RECENT), localStorage.getItem(OWNER)]
  /** Person 1 is signed in and has been to a page. */
  const firstPerson = async (remembered: boolean) => {
    if (remembered) localStorage.setItem(REMEMBERED, ANA)
    else sessionStorage.setItem(OWN.session, OLGA)
    answers['auth/me'] = me(1)
    await load('/teams')
    localStorage.setItem(RECENT, '["/teams"]')
  }

  it.each([['remembered for all tabs', true], ['of one tab', false]])('are kept for them and dropped for another person after the factory ended a session %s', async (_kind, remembered) => {
    for (const [userId, left] of [[2, null], [1, '["/teams"]']] as const) {
      sessionStorage.clear(); localStorage.clear(); answers = {}
      // The first person of this browser. Their identity read fails, so the sign-in alone says whose the pages are.
      answers['auth/me'] = () => json(500)
      await load('/sign-in')
      await act(async () => { await finishSignin(ANA, '/work', vi.fn(), remembered, 1) })
      await follow()
      localStorage.setItem(RECENT, '["/teams"]')
      answers['auth/me'] = () => json(401, { detail: 'user_session_invalid' })
      await act(async () => { await requestAuthRefresh(); await turn() })
      expect([getUserSession(), localStorage.getItem(RECENT)]).toEqual([null, '["/teams"]'])
      answers['auth/me'] = me(userId)
      await load('/sign-in')
      await act(async () => { await finishSignin(BEN, '/work', vi.fn(), remembered, userId) })
      expect(lists()).toEqual([left, String(userId)])
    }
  })

  it('are dropped when the page finds that another person signed in in another tab', async () => {
    await firstPerson(true)
    localStorage.setItem(REMEMBERED, BEN)
    answers['auth/me'] = me(2)
    await load('/teams')
    expect(lists()).toEqual([null, '2'])
  })

  it.each([['known', false], ['still to come at the sign-in', true]])('are left alone when sign-in is not required and the status is %s', async (_when, late) => {
    status = { ...ON, remembered_sessions: undefined }
    localStorage.setItem(OWNER, '1') // From a time when sign-in was required.
    await firstPerson(false)
    answers['auth/me'] = me(2)
    await act(async () => { await requestAuthRefresh(); await turn() })
    const statusCame = late ? later('auth/status', status) : undefined
    await load('/sign-in')
    await act(async () => { await finishSignin(BEN, '/work', vi.fn(), false, 3) })
    if (statusCame) {
      // The reply for the session before is dropped, and the page asks again.
      delete answers['auth/status']
      await statusCame()
    }
    expect(lists()).toEqual(['["/teams"]', '1'])
  })

  // The status of the page fails or is slow. The sign-in does not wait, and the lists are decided when the status comes.
  it.each<[string, string | null, number, 'fails' | 'is late', [string | null, string]]>([
    ['another person', '1', 2, 'fails', [null, '2']],
    ['another person', '1', 2, 'is late', [null, '2']],
    ['the same person', '1', 1, 'is late', ['["/teams"]', '1']],
    ['the first person with an id', null, 2, 'fails', ['["/teams"]', '2']],
  ])('wait for the status at a sign-in by %s (before: %s, id %i) when it %s', async (_who, owner, userId, how, expected) => {
    sessionStorage.setItem(OWN.session, OLGA)
    localStorage.setItem(RECENT, '["/teams"]')
    if (owner) localStorage.setItem(OWNER, owner)
    answers['auth/me'] = () => json(500) // The status alone decides.
    const statusCame = how === 'is late' ? later('auth/status', ON) : undefined
    if (!statusCame) answers['auth/status'] = () => json(500)
    await load('/sign-in')
    await act(async () => { await finishSignin(BEN, '/work', vi.fn(), false, userId) })
    expect(lists()).toEqual(['["/teams"]', owner])
    delete answers['auth/status'] // A reply for the session before is dropped, and the page asks again.
    if (statusCame) await statusCame()
    else await act(async () => { await requestAuthRefresh(); await turn() })
    expect(lists()).toEqual(expected)
  })

  // The sidebar of the page that opens after a sign-in, while the status is still unknown.
  const showSidebar = async () => {
    cleanup()
    await act(async () => { render(<MemoryRouter><ProviderProvider><SidebarContext.Provider value={{ collapsed: false, setCollapsed: () => {} }}>
      <Sidebar />
    </SidebarContext.Provider></ProviderProvider></MemoryRouter>) })
  }
  const shown = () => [
    screen.queryByRole('navigation', { name: 'Recent' })?.textContent ?? null,
    screen.getByRole('button', { name: /^(Expand|Collapse) Insights$/ }).getAttribute('aria-expanded'),
  ]
  const stored = () => [...lists(), localStorage.getItem(PRODUCT_STORAGE_KEYS.navOpen)]

  it.each<[string, object, boolean, boolean, (string | null)[], (string | null)[]]>([
    ['is required', ON, false, false, [null, '2', null], [null, 'false']],
    ['is required, after a reload', ON, true, false, [null, '2', null], [null, 'false']],
    ['is not required', { ...ON, remembered_sessions: undefined }, false, false, ['["/work"]', '1', '["/insights"]'], ['RecentWork', 'true']],
    ['is required, after the first person signs in again', ON, false, true, ['["/work"]', '1', '["/insights"]'], ['RecentWork', 'true']],
  ])('are not shown or written in the sidebar until the status says that sign-in %s', async (_name, answer, reload, firstAgain, kept, visible) => {
    answers['agent-teams/presets'] = () => json(200, { presets: [] })
    answers['factory/campaigns'] = () => json(200, { campaigns: [] })
    answers['auth/me'] = () => json(500)
    const firstStatus = later('auth/status', ON) // For a session that has changed when it comes: it decides nothing.
    localStorage.setItem(RECENT, '["/work"]'); localStorage.setItem(OWNER, '1'); localStorage.setItem(PRODUCT_STORAGE_KEYS.navOpen, '["/insights"]')
    await load('/sign-in')
    await act(async () => { await finishSignin(BEN, '/work', vi.fn(), false, 2) })
    if (firstAgain) await act(async () => { await finishSignin(ANA, '/work', vi.fn(), false, 1) })
    if (reload) await load('/sign-in')
    await showSidebar()
    expect(shown()).toEqual(firstAgain ? visible : [null, 'false'])
    if (!firstAgain) {
      await userEvent.click(screen.getByRole('button', { name: 'Expand Teams' }))
      await act(async () => { recordPath('/teams', ''); await turn() }) // A page that is opened while the sign-in waits.
    }
    expect(stored()).toEqual(['["/work"]', '1', '["/insights"]'])

    status = answer
    delete answers['auth/status']
    await firstStatus()
    expect([...stored(), localStorage.getItem(PRODUCT_STORAGE_KEYS.navPending)]).toEqual([...kept, null])
    expect(shown()).toEqual(visible)
    // The next change writes only what the sidebar shows now.
    await userEvent.click(screen.getByRole('button', { name: /^(Expand|Collapse) Teams$/ }))
    expect(JSON.parse(localStorage.getItem(PRODUCT_STORAGE_KEYS.navOpen)!)).toEqual([...JSON.parse(kept[2] ?? '[]'), '/teams'])
  })

  it.each<[string, boolean, () => unknown]>([
    ['another tab', true, () => localStorage.setItem(REMEMBERED, BEN)],
    ['this tab', false, () => finishSignin(BEN, '/work', vi.fn(), false, 2)],
  ])('keep their owner when a late answer is about the person before a sign-in in %s', async (_where, remembered, signIn) => {
    await firstPerson(remembered)
    const answer = later('auth/me', person(1))
    await act(async () => { void requestAuthRefresh(); await turn() })
    await act(async () => { await signIn(); await turn() })
    localStorage.setItem(OWNER, '2'); localStorage.setItem(RECENT, '["/work"]')
    await answer()
    expect(lists()).toEqual(['["/work"]', '2'])
  })
})

describe('the question "Continue as …"', () => {
  const asked = async (session: string | null = ANA) => {
    sessionStorage.setItem(OWN.ask, '1')
    if (session) localStorage.setItem(REMEMBERED, session)
    await load('/sign-in?returnTo=%2Fteams')
  }
  const question = () => screen.queryByText(/Somebody is signed in on this browser/)

  it('names the person, sends their session for nothing else, and goes on as them', async () => {
    await asked()
    expect(await screen.findByRole('button', { name: 'Continue as ana' })).toBeEnabled()
    await apiFetch('teams')
    expect([calls.filter(({ credential }) => credential), getUserSession(), sessionStorage.getItem(OWN.ask)]).toEqual([[{ path: 'auth/me', credential: ANA }], null, '1'])
    expect(screen.queryByRole('group', { name: /Signed in as/ })).toBeNull()
    await click('Continue as ana')
    expect([loadPage, stored()]).toEqual([expect.toSatisfy(() => vi.mocked(loadPage).mock.calls.join() === '/teams'), [ANA, null, null, null]])
    await follow()
    await signedInAs('ana')
  })

  it.each(['nobody is remembered', 'the tab has a key', 'the tab has a session', 'no mark', 'no offer', 'it cannot be read'])('is not asked when %s', async (why) => {
    if (why === 'the tab has a key') sessionStorage.setItem(OWN.key, KEY)
    if (why === 'the tab has a session') sessionStorage.setItem(OWN.session, OLGA)
    if (why === 'no offer') status = { ...ON, remembered_sessions: false }
    if (why === 'it cannot be read') refuse('getItem', (_area, key) => key === REMEMBERED)
    await asked(why.startsWith('nobody') ? null : ANA)
    if (why === 'no mark') { sessionStorage.clear(); await load('/sign-in') }
    expect(question()).toBeNull()
    expect(calls.filter(({ credential }) => credential === ANA).length).toBe(why === 'no mark' ? 2 : 0)
    expect(isBlocked()).toBe(false)
  })

  it.each(['storage', 'pageshow', 'visibilitychange'])('follows the browser: %s; a late name of the earlier person is not shown', async (event) => {
    let late: (response: Response) => void = () => {}
    answers['auth/me'] = () => new Promise((resolve) => { late = resolve })
    await asked()
    expect(screen.getByRole('button', { name: 'Continue as …' })).toBeDisabled()
    delete answers['auth/me']
    otherTab(BEN, event === 'storage' ? undefined : new Event(event))
    if (event === 'visibilitychange') act(() => { document.dispatchEvent(new Event(event)) })
    await screen.findByRole('button', { name: 'Continue as ben' })
    await act(async () => { late(json(401, { detail: 'user_session_invalid' })); await turn() })
    expect(screen.getByRole('button', { name: 'Continue as ben' })).toBeEnabled()
    otherTab(null)
    expect(question()).toBeNull()
  })

  it('asks again when the browser remembers another person by now', async () => {
    await asked()
    await screen.findByRole('button', { name: 'Continue as ana' })
    localStorage.setItem(REMEMBERED, BEN) // This tab has not heard of it.
    await click('Continue as ana')
    expect([loadPage, sessionStorage.getItem(OWN.ask), getUserSession()]).toEqual([expect.toSatisfy(() => vi.mocked(loadPage).mock.calls.length === 0), '1', null])
    await click('Continue as ben')
    expect(loadPage).toHaveBeenCalledExactlyOnceWith('/teams')
  })

  it.each([['the remembered session', 'getItem', REMEMBERED], ['the mark', 'removeItem', OWN.ask]] as const)('blocks when the browser refuses %s', async (_name, method, name) => {
    await asked()
    await screen.findByRole('button', { name: 'Continue as ana' })
    const button = screen.getByRole('button', { name: 'Continue as ana' })
    refuse(method, (_area, key) => key === name)
    act(() => button.click())
    expect([isBlocked(), getUserSession(), vi.mocked(loadPage).mock.calls]).toEqual([true, null, []])
    vi.restoreAllMocks()
    expect(stored()).toEqual([ANA, null, null, '1'])
  })

  it.each([['the same', ANA, null], ['a newer', 'ben-newer', 'ben-newer']])('a 401 takes the offer back; the browser then has %s session', async (_name, then, left) => {
    answers['auth/me'] = () => { delete answers['auth/me']; return json(401, { detail: 'user_session_invalid' }) }
    const release = holdLock()
    await asked()
    expect(question()).toBeNull()
    localStorage.setItem(REMEMBERED, then)
    release()
    await act(turn)
    expect([localStorage.getItem(REMEMBERED), isBlocked(), sessionStorage.getItem(OWN.ask), revoked()]).toEqual([left, false, '1', []])
    if (left) await screen.findByRole('button', { name: 'Continue as ben' })
    else expect(question()).toBeNull()
  })

  it('a 401 blocks the page when another tab holds the lock for five seconds', async () => {
    answers['auth/me'] = () => json(401)
    const release = holdLock()
    vi.useFakeTimers({ shouldAdvanceTime: true })
    await asked()
    await act(() => vi.advanceTimersByTimeAsync(5_000))
    expect([isBlocked(), localStorage.getItem(REMEMBERED)]).toEqual([true, ANA])
    release()
    await act(() => vi.advanceTimersByTimeAsync(0))
    expect(localStorage.getItem(REMEMBERED)).toBeNull()
  })

  it('an answer that comes after a block changes nothing', async () => {
    let late: (response: Response) => void = () => {}
    answers['auth/me'] = () => new Promise((resolve) => { late = resolve })
    await asked()
    act(() => { refuse('removeItem', () => true); setOperatorToken(NEW); clearOperatorToken() })
    vi.restoreAllMocks()
    await act(async () => { late(json(401)); await turn() })
    expect([isBlocked(), localStorage.getItem(REMEMBERED), question()]).toEqual([true, ANA, null])
  })

  it('without an answer nobody is named, and nobody can go on', async () => {
    answers['auth/me'] = () => json(500)
    await asked()
    expect(await screen.findByText(/The factory did not say who it is/)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Continue as …' })).toBeDisabled()
    expect(localStorage.getItem(REMEMBERED)).toBe(ANA)
  })
})

// Every storage call of every step, refused. The start belongs to olga (own) and ana (remembered), the new sign-in to ben.
const STEPS: Record<string, () => unknown> = {
  'decision': () => undefined,
  'sign-in': () => finishSignin(BEN, '/teams', vi.fn()),
  'sign-in for all': async () => { await finishes(BEN); [...document.querySelectorAll('button')].find(({ textContent }) => textContent === 'Continue')?.click() },
  'continue': async () => { await act(turn); [...document.querySelectorAll('button')].find(({ textContent }) => textContent === 'Continue as ana')?.click() },
  'key dialog': () => setOperatorToken(NEW),
  'forget key': () => clearOperatorToken(),
  'sign-out': async () => { await act(async () => screen.getByRole('button', { name: 'Sign out options' }).click()); screen.getByRole('menuitem', { name: 'Sign out' }).click() },
  'a 401': () => { answers.teams = () => json(401, { detail: 'user_session_invalid' }); return apiFetch('teams').finally(() => { delete answers.teams }) },
  'other tab': () => window.dispatchEvent(new StorageEvent('storage', { key: REMEMBERED })),
  'back': () => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })),
}
type Who = string | null
/** With working storage: who the next request is from (or the page loads), who the next page is, and the least number of refused runs. */
const ROWS: [string, { session?: string; key?: string; ask?: string }, Record<string, [Who, Who, number]>][] = [
  ['own session', { session: OLGA }, { 'sign-in for all': [LOADS, BEN, 82], decision: [OLGA, OLGA, 48], 'sign-in': [LOADS, BEN, 13], 'key dialog': [OLGA, OLGA, 13], 'sign-out': [LOADS, null, 30], 'a 401': [null, null, 30], 'other tab': [OLGA, OLGA, 0], back: [LOADS, OLGA, 0] }],
  ['own key', { key: KEY }, { 'sign-in for all': [LOADS, BEN, 87], decision: [KEY, KEY, 57], 'sign-in': [LOADS, BEN, 56], 'key dialog': [NEW, NEW, 13], 'forget key': [null, null, 35], 'other tab': [KEY, KEY, 0], back: [LOADS, KEY, 0] }],
  ['both', { session: OLGA, key: KEY }, { 'sign-in for all': [LOADS, BEN, 93], decision: [OLGA, OLGA, 48], 'sign-in': [LOADS, BEN, 56], 'key dialog': [OLGA, OLGA, 13], 'forget key': [OLGA, OLGA, 35], 'sign-out': [LOADS, KEY, 30], 'a 401': [KEY, KEY, 30], 'other tab': [OLGA, OLGA, 0], back: [LOADS, OLGA, 0] }],
  ['ask', { ask: '1' }, { 'sign-in for all': [LOADS, BEN, 85], decision: [null, null, 57], 'sign-in': [LOADS, BEN, 13], 'key dialog': [NEW, NEW, 13], 'other tab': [null, null, 0], back: [LOADS, null, 0] }],
  ['asked', { ask: '1' }, { continue: [LOADS, ANA, 16] }],
  ['nobody', {}, { 'sign-in for all': [LOADS, BEN, 87], decision: [null, null, 86], 'sign-in': [LOADS, BEN, 13], 'key dialog': [NEW, NEW, 13], 'other tab': [LOADS, BEN, 3], back: [LOADS, null, 0] }],
  ['shared', {}, { 'sign-in for all': [LOADS, BEN, 76], decision: [ANA, ANA, 98], 'sign-in': [LOADS, BEN, 13], 'key dialog': [NEW, NEW, 13], 'sign-out': [LOADS, null, 72], 'a 401': [null, null, 77], 'other tab': [LOADS, BEN, 3], back: [LOADS, ANA, 0] }],
]
const MARK = `tab setItem ${OWN.ask}`
type Refusal = { at: number; how: 'once' | 'ignored' | 'for good' | 'until the step has ended' }

/** Run one step. The storage refuses the calls that `refusals` name by their number. Then other tabs and requests go on, and the page is loaded by hand. */
async function trial(own: (typeof ROWS)[number][1], remembered: boolean, step: string, refusals: Refusal[]) {
  vi.restoreAllMocks(); cleanup()
  await turn() // The page of the last trial ends: its answers do not arrive in this one.
  sessionStorage.clear(); localStorage.clear(); answers = {}
  for (const name of ['session', 'key', 'ask'] as const) if (own[name]) sessionStorage.setItem(OWN[name], own[name])
  if (remembered) localStorage.setItem(REMEMBERED, ANA)
  if (step !== 'decision') await load()
  if (step === 'other tab') localStorage.setItem(REMEMBERED, BEN)
  const seen: string[] = []
  let [ended, marksRefused] = [false, 0]
  for (const method of ['getItem', 'setItem', 'removeItem'] as const) refuse(method, (area, key) => {
    if (/actor|provider|nav|EndedEverywhere|EndedSession/.test(key)) return false // No credentials.
    const call = `${area === localStorage ? 'browser' : 'tab'} ${method}`
    const at = seen.push(`${call} ${key}`) - 1
    const refusal = refusals.find(({ at: from, how }) => how === 'once' || how === 'ignored' ? from === at : seen[from]?.startsWith(call) && (how === 'for good' || !ended))
    if (refusal && seen[at] === MARK) marksRefused++
    return refusal?.how === 'ignored' ? 'ignored' : refusal !== undefined
  })
  calls = []
  await (step === 'decision' ? load() : act(async () => { await STEPS[step]() }))
  // The step has ended when a whole turn of the event loop makes no more storage calls.
  for (let before = -1; before !== seen.length;) { before = seen.length; await act(turn) }
  const during = [...seen]
  ended = true
  act(() => { for (const target of [window, document]) for (const event of ['storage', 'pageshow', 'visibilitychange']) target.dispatchEvent(new Event(event)) })
  const blocked = isBlocked()
  if (blocked) { setOperatorToken('late-key'); finishSignin('late-session', '/teams', vi.fn()) }
  const sent = calls.length
  await act(async () => { await apiFetch('teams').catch(() => undefined) })
  const requests = calls.slice(sent).filter(({ path }) => path === 'teams')
  const loads = vi.mocked(loadPage).mock.calls.length
  const run = { revocable: sessionToRevoke(), seen: during, requests, loads, calls: [...calls], outcome: blocked ? 'blocked' : loads ? LOADS : requests[0].credential }
  vi.restoreAllMocks()
  await load()
  return { ...run, marksRefused, next: getUserSession() ?? getOperatorToken(), browser: Object.keys(localStorage).filter((key) => ![ANA, BEN].includes(localStorage[key]) || key !== REMEMBERED) }
}

describe('every storage call of every step, refused', () => {
  beforeEach(() => {
    migrateBrowserStorage() // The first conversion of the old names happens once per browser; it has its own test above.
    // React's development build reads a store twice until it has warned once. The page of a user never does.
    vi.spyOn(console, 'error').mockImplementation(() => {})
    let reads = 0
    renderHook(() => useSyncExternalStore(() => () => {}, () => Math.min(reads++, 1)))
  })

  it.each(ROWS.flatMap(([name, own, steps]) => (name === 'shared' || name === 'asked' ? [true] : name === 'nobody' ? [false] : [false, true]).flatMap((remembered) => (
    Object.keys(steps).map((step) => [name, remembered, step, own, steps[step]] as const)))))('%s (ana remembered: %s): %s', async (name, remembered, step, start, [expected, next, cases]) => {
    const before = start.session ?? start.key ?? (name === 'shared' ? ANA : null)
    const works = await trial(start, remembered, step, [])
    expect([works.outcome, works.next]).toEqual([expected, next])
    const refusals: Refusal[][] = works.seen.flatMap((call, at) => (['once', 'for good', 'until the step has ended', ...(/getItem|claude/.test(call) ? [] : ['ignored' as const])] as const).map((how) => [{ at, how }]))
    for (const refused of refusals) {
      const run = await trial(start, remembered, step, refused)
      const where = JSON.stringify([refused, refused.map(({ at }) => run.seen[at]), run.outcome])
      // The remembered session may stay unread at the decision: then the page does not share. A tab with entries of its own reads it only to ask.
      const real = name === 'nobody' || name === 'shared' ? refused : refused.filter(({ at }) => !run.seen[at].startsWith('browser getItem'))
      const mayGoOn = !real.length || (step === 'decision' && refused.every(({ at }) => run.seen[at].startsWith('browser')))
      // A mark that is refused once is written again after the removal.
      const markedAgain = real.length === 1 && ['once', 'ignored'].includes(real[0].how) && [works.seen[real[0].at], works.seen[real[0].at - 1]].includes(MARK)
      // These two change the remembered session or agree to it: each refusal has its own test above. Whoever goes on here is the new person.
      const shares = step === 'sign-in for all' || step === 'continue'
      expect(shares ? ['blocked', LOADS, ...(step === 'continue' ? [null] : [])] : mayGoOn ? [expected, null] : [markedAgain ? expected : 'blocked'], where).toContain(run.outcome)
      if (shares && run.outcome === LOADS) expect(run.next, where).toBe(next)
      // 1. Nobody else's credential. After a refusal none but in a revocation, and no page load by itself.
      expect(run.calls.filter(({ path, credential }) => path !== 'auth/sign-out' && ![null, before, expected].includes(credential) && !(path === 'auth/me' && credential === (step === 'other tab' ? BEN : ANA))), where).toEqual([])
      if (run.outcome === 'blocked') expect([run.requests, run.loads], where).toEqual([[], 0])
      // The accepted limit: without its mark, a blocked tab that is loaded by hand can start as the remembered person.
      const mine = step === 'sign-in for all' ? [start.session, start.key] : [before]
      expect([null, next, ...mine, ...(run.marksRefused > 1 ? [ANA] : [])], where).toContain(run.next)
      // 2. A sign-out sends its revocation, and a session that nobody will use is ended.
      const ends = run.calls.filter(({ path }) => path === 'auth/sign-out').map(({ credential }) => credential)
      if (step === 'sign-out') expect(ends.filter((credential) => credential === before), where).toHaveLength(1)
      if (step === 'a 401') expect(run.revocable, where).toBe(run.outcome === 'blocked' ? before : null)
      if (step.startsWith('sign-in')) expect(ends.includes(BEN), where).toBe(run.outcome === 'blocked')
      if (step === 'sign-in for all' && run.outcome === 'blocked') expect(run.revocable, where).toBe(BEN)
      // 3. Nothing but a session is stored for all tabs.
      expect(run.browser, where).toEqual([])
      // What the page still does after a refusal is refused too. A decision that has blocked the page has nothing more to do.
      if (refused.length === 1 && refused[0].how === 'once' && !(step === 'decision' && run.outcome === 'blocked')) {
        for (let at = refused[0].at + 1; at < run.seen.length; at++) refusals.push([...refused, { at, how: 'once' }])
      }
    }
    expect(refusals.length).toBeGreaterThanOrEqual(cases) // More where the page also reads whether it can ask.
  })
})
