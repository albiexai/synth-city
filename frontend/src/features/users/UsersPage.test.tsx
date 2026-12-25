import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Sidebar } from '@/components/layout/Sidebar'
import { flattenNav } from '@/components/layout/navTable'
import { SidebarContext } from '@/contexts/SidebarContext'
import type { AuthStatus } from '@/features/auth/types'
import type { Permissions } from '@/features/auth/usePermissions'
import { DOC_PATHS, docsUrl } from '@/lib/constants'
import { UsersPage } from './UsersPage'
import type { FactoryUser, GithubAccount, UserHistory } from './api'

const auth = vi.hoisted(() => ({ mode: 'session' as Permissions['mode'], role: 'admin' as Permissions['role'] }))
vi.mock('@/features/auth/usePermissions', () => ({ usePermissions: () => auth }))
// The page reads the status and the identity read from the auth state: a known state, as after a finished read.
const authState = vi.hoisted(() => ({ status: { signin_enabled: true, device_flow_enabled: false } as AuthStatus | null, me: null as { sign_in_method?: string } | null, statusFailed: false, identityReadFinished: true }))
vi.mock('@/features/auth/useSession', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/features/auth/useSession')>(),
  useAuthState: () => authState,
}))

const bootstrap: FactoryUser = {
  id: 1, github_login: null, github_user_id: null, github_avatar_url: null, display_name: 'Director',
  role: 'admin', is_bootstrap: true, directed_preset_ids: [7], last_signed_in_at: null,
}
const member: FactoryUser = {
  id: 2, github_login: 'mpatel', github_user_id: 51, github_avatar_url: null, display_name: 'M Patel',
  role: 'member', is_bootstrap: false, directed_preset_ids: [7, 11], last_signed_in_at: null,
}
const account: GithubAccount = {
  github_user_id: 48213907, login: 'kchen-dev', name: 'Kai Chen', avatar_url: null, created_at: '2019-01-02T03:04:05Z',
}
const teams = [{ id: 7, name: 'Synth City core team' }, { id: 11, name: 'Docs team' }]
type Call = { method: string; path: string; body: unknown }
const json = (body: unknown, status = 200) => Response.json(body, { status })

function serve(handler: (call: Call) => Response | undefined = () => undefined) {
  const calls: Call[] = []
  vi.stubGlobal('fetch', vi.fn(async (resource: string, options?: RequestInit) => {
    const url = new URL(resource, 'http://localhost')
    const call = {
      method: options?.method ?? 'GET',
      path: url.pathname.replace(/^\/api\/v1\//, ''),
      body: typeof options?.body === 'string' ? JSON.parse(options.body) : undefined,
    }
    calls.push(call)
    return handler(call) ?? json(call.path === 'users' ? [bootstrap, member]
      : call.path === 'users/history' ? { removed: [], next_page: null, bootstrap_claim: null }
      : call.path === 'agent-teams/presets' ? { presets: teams } : {})
  }))
  return calls
}

function show() {
  const actor = userEvent.setup()
  render(<MemoryRouter initialEntries={['/users']}>
    <SidebarContext.Provider value={{ collapsed: false, setCollapsed: () => {} }}>
      <Sidebar />
    </SidebarContext.Provider>
    <UsersPage />
  </MemoryRouter>)
  return actor
}

beforeEach(() => {
  auth.mode = 'session'
  auth.role = 'admin'
  Object.assign(authState, { status: { signin_enabled: true, device_flow_enabled: false }, me: null, statusFailed: false, identityReadFinished: true })
  localStorage.clear()
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('test_add_user_shows_resolved_account before submitting its numeric identity', async () => {
  const calls = serve((call) => call.path === 'users/github/kchen-dev' ? json(account)
    : call.method === 'POST' && call.path === 'users' ? json(member, 201) : undefined)
  const actor = show()
  await actor.click(screen.getByRole('button', { name: 'Add user' }))
  const dialog = within(screen.getByRole('dialog'))
  await actor.type(dialog.getByRole('textbox', { name: 'GitHub login' }), 'kchen-dev')
  expect(calls.filter(({ method }) => method === 'POST')).toEqual([])
  await actor.click(dialog.getByRole('button', { name: 'Check account' }))
  expect(await dialog.findByText(/GitHub account 48213907/)).toBeInTheDocument()
  expect(calls.filter(({ method }) => method === 'POST')).toEqual([])
  await actor.click(dialog.getByRole('button', { name: 'Add kchen-dev' }))
  await waitFor(() => expect(calls.find(({ method }) => method === 'POST')).toMatchObject({
    path: 'users', body: { github_login: 'kchen-dev', github_user_id: 48213907, role: 'member' },
  }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
})

it('test_unknown_login_message', async () => {
  const calls = serve((call) => call.path === 'users/github/unknown' ? json({ detail: 'github_login_not_found' }, 404) : undefined)
  const actor = show()
  await actor.click(screen.getByRole('button', { name: 'Add user' }))
  const dialog = within(screen.getByRole('dialog'))
  await actor.type(dialog.getByRole('textbox', { name: 'GitHub login' }), 'unknown')
  await actor.click(dialog.getByRole('button', { name: 'Check account' }))
  expect(await dialog.findByRole('alert')).toHaveTextContent('GitHub account “unknown” was not found.')
  expect(calls.some(({ method }) => method === 'POST')).toBe(false)
})

it('shows admin history and the current claim date, and loads older entries', async () => {
  const claimed = { ...bootstrap, github_login: 'first-admin', github_user_id: 17 }
  const current: UserHistory = {
    removed: [{ id: 8, github_login: 'departed', display_name: 'Departed User', role: 'member',
      removed_at: '2026-12-04T12:00:00Z', removed_by: 'first-admin' }],
    next_page: { id: 8, removed_at: '2026-12-04T12:00:00Z' },
    bootstrap_claim: { github_login: 'first-admin', github_user_id: 17, claimed_at: '2026-12-01T10:00:00Z' },
  }
  let historyReads = 0
  const calls = serve((call) => {
    if (call.path === 'users') return json([claimed, member])
    if (call.path === 'users/history') {
      if (++historyReads === 1) return json(current)
      return json({ ...current, next_page: null, removed: [
        { id: 6, github_login: null, display_name: 'Legacy User', role: 'admin',
          removed_at: '2026-12-02T12:00:00Z', removed_by: null },
      ] })
    }
  })

  const actor = show()
  const claim = within(await screen.findByRole('region', { name: 'Bootstrap claim' }))
  expect(claim.getByText('Claimed first-admin')).toBeVisible()
  expect(await claim.findByText('Dec 1, 2026')).toHaveAttribute('datetime', '2026-12-01T10:00:00Z')
  expect(claim.queryByRole('button', { name: 'Undo claim' })).not.toBeInTheDocument()
  const history = within(screen.getByRole('region', { name: 'Removed users' }))
  expect(history.getByText('departed', { exact: true })).toBeVisible()
  expect(history.getByText('Removed', { exact: true })).toBeVisible()
  expect(history.getByText(/by first-admin/)).toBeVisible()
  await actor.click(history.getByRole('button', { name: 'Load older entries' }))
  expect(await history.findByText('Legacy User')).toBeVisible()
  expect(history.getByText(/Remover unavailable/)).toBeVisible()
  expect(history.getByText('departed', { exact: true })).toBeVisible()
  expect(history.queryByRole('button', { name: 'Load older entries' })).not.toBeInTheDocument()
  expect(calls.filter(({ path }) => path === 'users/history')).toHaveLength(2)
})

it('drops previously loaded history when the next page is refused', async () => {
  let historyReads = 0
  serve((call) => {
    if (call.path !== 'users/history') return
    if (++historyReads > 1) return json({ detail: { code: 'admin_required' } }, 403)
    const removed = { id: 8, github_login: 'departed', display_name: 'Departed User', role: 'member',
      removed_at: '2026-12-04T12:00:00Z', removed_by: 'first-admin' }
    return json({
      removed: [removed], next_page: { id: removed.id, removed_at: removed.removed_at }, bootstrap_claim: null,
    })
  })

  const actor = show()
  const history = within(screen.getByRole('region', { name: 'Removed users' }))
  expect(await history.findByText('departed')).toBeVisible()
  await actor.click(history.getByRole('button', { name: 'Load older entries' }))
  await history.findByRole('alert')
  expect(history.queryByText('departed')).not.toBeInTheDocument()
})

it.each([
  { scenario: 'verified ID after a rename', row: { ...member, github_user_id: account.github_user_id }, open: 'mpatel' },
  { scenario: 'case-insensitive legacy login', row: { ...member, github_user_id: null, github_login: 'KCHEN-DEV' }, open: 'KCHEN-DEV' },
  { scenario: 'no row available', row: null, open: null },
  { scenario: 'same login with a different verified ID', row: { ...member, github_login: account.login }, open: null },
  { scenario: 'fixed first admin', row: { ...bootstrap, github_user_id: account.github_user_id }, open: null },
])('opens only the resolved editable user from a duplicate refusal ($scenario)', async ({ row, open }) => {
  const calls = serve((call) => {
    if (call.path === `users/github/${account.login}`) return json(account)
    if (call.path === 'users') {
      return call.method === 'POST' ? json({ detail: { code: 'user_exists' } }, 409) : json(row ? [row] : [])
    }
  })
  const actor = show()
  await actor.click(screen.getByRole('button', { name: 'Add user' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Add user' }))
  await actor.type(dialog.getByRole('textbox', { name: 'GitHub login' }), account.login)
  await actor.click(dialog.getByRole('button', { name: 'Check account' }))
  const add = await dialog.findByRole('button', { name: `Add ${account.login}` })
  expect(dialog.queryByRole('button', { name: /^Open / })).not.toBeInTheDocument()
  await actor.click(add)
  const alert = await dialog.findByRole('alert')
  const loginField = dialog.getByRole('textbox', { name: 'GitHub login' })

  if (open) {
    // #2240: the refusal describes the login field, which shows as invalid; Open keeps the link's primary color.
    expect(loginField).toHaveAccessibleDescription(`${account.login} is already a user. Open ${open}`)
    expect(loginField).toHaveAttribute('aria-invalid', 'true')
    expect(loginField).toHaveClass('border-destructive')
    expect(within(alert).getByRole('button', { name: `Open ${open}` })).not.toHaveClass('text-inherit')
    await actor.click(within(alert).getByRole('button', { name: `Open ${open}` }))
    expect(await screen.findByRole('dialog', { name: `Edit ${open}` })).toBeVisible()
    expect(screen.queryByRole('dialog', { name: 'Add user' })).not.toBeInTheDocument()
  } else {
    expect(alert).toHaveTextContent('A user with that GitHub login already exists.')
    expect(within(alert).queryByRole('button', { name: /^Open / })).not.toBeInTheDocument()
    // A refusal with nothing to open keeps the field neutral and undescribed.
    expect(loginField).not.toHaveAttribute('aria-describedby')
    expect(loginField).not.toHaveAttribute('aria-invalid')
    expect(loginField).not.toHaveClass('border-destructive')
  }
  expect(calls.filter(({ method }) => method === 'POST')).toEqual([
    { method: 'POST', path: 'users', body: { github_login: account.login, github_user_id: account.github_user_id, role: 'member' } },
  ])
  expect(calls.some(({ method }) => method === 'PATCH' || method === 'DELETE')).toBe(false)
})

it('clears the duplicate action when the GitHub login changes', async () => {
  serve((call) => {
    if (call.path === `users/github/${account.login}`) return json(account)
    if (call.path === 'users') {
      return call.method === 'POST' ? json({ detail: { code: 'user_exists' } }, 409)
        : json([{ ...member, github_user_id: account.github_user_id }])
    }
  })
  const actor = show()
  await actor.click(screen.getByRole('button', { name: 'Add user' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Add user' }))
  const login = dialog.getByRole('textbox', { name: 'GitHub login' })
  await actor.type(login, account.login)
  await actor.click(dialog.getByRole('button', { name: 'Check account' }))
  await actor.click(await dialog.findByRole('button', { name: `Add ${account.login}` }))
  expect(await dialog.findByRole('button', { name: 'Open mpatel' })).toBeVisible()

  expect(login).toHaveAttribute('aria-invalid', 'true')
  await actor.clear(login)
  await actor.type(login, 'different-login')
  expect(dialog.queryByRole('button', { name: 'Open mpatel' })).not.toBeInTheDocument()
  expect(login).not.toHaveAttribute('aria-describedby')
  expect(login).not.toHaveAttribute('aria-invalid')
  expect(login).not.toHaveClass('border-destructive')
  expect(dialog.queryByRole('alert')).not.toBeInTheDocument()
  expect(dialog.getByRole('button', { name: 'Check account' })).toBeEnabled()
})

it('test_remove_last_director_lists_teams_with_links', async () => {
  serve((call) => call.method === 'DELETE' && call.path === 'users/2'
    ? json({ detail: { code: 'last_team_director', team_ids: [7, 11] } }, 409) : undefined)
  const actor = show()
  await actor.click((await screen.findAllByRole('button', { name: 'Edit mpatel' }))[0])
  const dialog = within(screen.getByRole('dialog'))
  await actor.click(dialog.getByRole('button', { name: 'Remove user' }))
  expect(dialog.getByRole('heading', { name: 'Remove mpatel?' })).toBeVisible()
  await actor.click(dialog.getByRole('button', { name: 'Remove user' }))
  const alert = within(await dialog.findByRole('alert'))
  expect(alert.getByRole('link', { name: 'Synth City core team' })).toHaveAttribute('href', '/teams/7#directors')
  expect(alert.getByRole('link', { name: 'Docs team' })).toHaveAttribute('href', '/teams/11#directors')
  expect(dialog.queryByRole('button', { name: 'Remove user' })).not.toBeInTheDocument()
})

it.each([
  ['a GitHub session', 'session', 'github', false],
  ['a session of a factory without required sign-in', 'session', undefined, false],
  ['a local session', 'session', 'local', true],
  ['the emergency key', 'emergency_key', undefined, true],
] as const)('test_bootstrap_claim_only_with_emergency_key or a local session: %s', async (_name, mode, method, offered) => {
  auth.mode = mode
  authState.me = { sign_in_method: method }
  serve()
  show()
  await screen.findAllByText('First admin', { exact: false })
  const card = screen.queryByRole('region', { name: 'Claim your GitHub login' })
  expect(card !== null).toBe(offered)
  if (card) expect(card).toHaveTextContent(method === 'local' ? "signed in from the factory's own computer" : 'signed in with the emergency key')
  expect(screen.getByRole('link', { name: 'Users' })).toHaveAttribute('href', '/users')
})

it('a local session can undo the claim, and reads that it stays signed in', async () => {
  authState.me = { sign_in_method: 'local' }
  serve((call) => call.path === 'users' ? json([{ ...bootstrap, github_login: 'kchen-dev', github_user_id: 48213907 }]) : undefined)
  show()
  const card = within(await screen.findByRole('region', { name: 'Bootstrap claim' }))
  expect(card.getByRole('button', { name: 'Undo claim' })).toBeEnabled()
  expect(card.getByText(/ends its other sessions. You stay signed in here/)).toBeVisible()
})

it.each([
  ['github_unavailable', 502, { code: 'github_unavailable', message: 'GitHub could not be reached, so the account could not be checked.' }, 'GitHub could not be reached, so the account could not be checked.'],
  ['github_login_not_found', 404, 'github_login_not_found', 'GitHub account “kchen-dev” was not found'],
])('a local session reads why GitHub could not confirm the account: %s', async (_code, status, detail, reason) => {
  authState.me = { sign_in_method: 'local' }
  const calls = serve((call) => call.path === 'users/github/kchen-dev' ? json({ detail }, status) : undefined)
  const actor = show()
  const claim = within(await screen.findByRole('region', { name: 'Claim your GitHub login' }))
  await actor.type(claim.getByRole('textbox', { name: 'Your GitHub login' }), 'kchen-dev')
  await actor.click(claim.getByRole('button', { name: 'Check account' }))
  expect(await claim.findByRole('alert')).toHaveTextContent(reason)
  expect(calls.some(({ method }) => method === 'POST')).toBe(false)
})

it.each([
  ['is available', true, false],
  ['is not available', false, true],
  ['is not mentioned, because sign-in is not required', undefined, false],
])('says that other people need GitHub sign-in, and who gets in, when it %s', async (_name, available, shown) => {
  authState.status = { signin_enabled: true, device_flow_enabled: false, github_signin_available: available }
  serve((call) => call.path === 'users' ? json([bootstrap, member, { ...member, id: 3, github_login: 'old-name', github_user_id: null }]) : undefined)
  show()
  await screen.findAllByText('First admin', { exact: false })
  const add = screen.getByRole('button', { name: 'Add user' })
  const notice = screen.queryByRole('region', { name: 'Adding other people needs GitHub sign-in' })
  expect([notice !== null, add.hasAttribute('disabled')]).toEqual([shown, shown])
  expect(screen.queryByText(/Only the GitHub accounts listed here can sign in/) === null).toBe(shown)
  if (!notice) return
  expect(add).toHaveAccessibleDescription('Adding other people needs GitHub sign-in')
  expect(within(notice).getByRole('link', { name: /guide/ })).toHaveAttribute('href', docsUrl(DOC_PATHS.githubSignIn))
  // The first admin has no GitHub login yet, so nobody gets in as them.
  expect(within(notice).getAllByRole('listitem').map(({ textContent }) => textContent)).toEqual(['mpatel', 'old-name not verified'])
  expect(notice).toHaveTextContent('Whoever holds that name on GitHub gets in')
})

it('names nobody when no user has a GitHub login', async () => {
  authState.status = { signin_enabled: true, device_flow_enabled: false, github_signin_available: false }
  serve((call) => call.path === 'users' ? json([bootstrap]) : undefined)
  show()
  await screen.findAllByText('First admin', { exact: false })
  expect(screen.getByRole('region', { name: 'Adding other people needs GitHub sign-in' })).not.toHaveTextContent(/can sign in|not verified/)
})

it('test_claim_shows_account_before_confirm and can undo the completed claim', async () => {
  auth.mode = 'emergency_key'
  let first = bootstrap
  const calls = serve((call) => {
    if (call.path === 'users') return json([first, member])
    if (call.path === 'users/github/kchen-dev') return json(account)
    if (call.path === 'users/history') return json({
      removed: [], next_page: null,
      bootstrap_claim: first.github_login ? {
        github_login: first.github_login, github_user_id: first.github_user_id, claimed_at: '2026-12-04T12:00:00Z',
      } : null,
    })
    if (call.path === 'users/bootstrap/claim') {
      first = call.method === 'POST' ? { ...bootstrap, github_login: account.login, github_user_id: account.github_user_id } : bootstrap
      return json({})
    }
  })
  const actor = show()
  const claim = within(await screen.findByRole('region', { name: 'Claim your GitHub login' }))
  await actor.type(claim.getByRole('textbox', { name: 'Your GitHub login' }), 'kchen-dev')
  await actor.click(claim.getByRole('button', { name: 'Check account' }))
  expect(await claim.findByText(/Is this you\?/)).toBeVisible()
  expect(calls.filter(({ method }) => method === 'POST')).toEqual([])
  await actor.click(claim.getByRole('button', { name: 'Yes, claim kchen-dev' }))
  const completed = within(await screen.findByRole('region', { name: 'Bootstrap claim' }))
  expect(completed.getByText('Claimed kchen-dev')).toBeVisible()
  expect(completed.getByText('(account 48213907)')).toBeVisible()
  expect(await completed.findByText('Dec 4, 2026')).toHaveAttribute('datetime', '2026-12-04T12:00:00Z')
  expect(calls.find(({ method }) => method === 'POST')).toMatchObject({
    path: 'users/bootstrap/claim', body: { github_login: 'kchen-dev', github_user_id: 48213907 },
  })
  await actor.click(completed.getByRole('button', { name: 'Undo claim' }))
  await screen.findByRole('region', { name: 'Claim your GitHub login' })
  expect(screen.queryByText('Dec 4, 2026')).not.toBeInTheDocument()
  expect(calls.some(({ method, path }) => method === 'DELETE' && path === 'users/bootstrap/claim')).toBe(true)
})

it.each([
  { mode: 'session', role: 'member' },
  { mode: 'signin_off', role: null },
] as const)('test_users_nav_hidden_from_members and direct access stops before reads ($mode)', (permissions) => {
  Object.assign(auth, permissions)
  authState.status = { signin_enabled: permissions.mode !== 'signin_off', device_flow_enabled: false }
  const calls = serve()
  show()
  expect(screen.getByText('Only admins can view Users.')).toBeVisible()
  expect(screen.queryByRole('link', { name: 'Users' })).not.toBeInTheDocument()
  expect(flattenNav({ role: permissions.role }).some(({ href }) => href === '/users')).toBe(false)
  expect(screen.queryByRole('button', { name: 'Add user' })).not.toBeInTheDocument()
  expect(calls.some(({ path }) => path === 'users')).toBe(false)
  expect(calls.some(({ path }) => path === 'users/history')).toBe(false)
})

it.each(['add', 'claim'] as const)('requires a new preview after an identity change (%s)', async (flow) => {
  auth.mode = flow === 'claim' ? 'emergency_key' : 'session'
  let previews = 0
  let writes = 0
  const endpoint = flow === 'claim' ? 'users/bootstrap/claim' : 'users'
  const calls = serve((call) => {
    if (call.path === 'users/github/kchen-dev') return json({ ...account, github_user_id: account.github_user_id + previews++ })
    if (call.path === endpoint && call.method === 'POST') {
      return ++writes === 1 ? json({ detail: 'github_identity_changed' }, 409) : json({}, 201)
    }
  })
  const actor = show()
  if (flow === 'add') await actor.click(screen.getByRole('button', { name: 'Add user' }))
  const form = within(flow === 'claim'
    ? await screen.findByRole('region', { name: 'Claim your GitHub login' }) : screen.getByRole('dialog'))
  await actor.type(form.getByRole('textbox', { name: /GitHub login/i }), 'kchen-dev')
  await actor.click(form.getByRole('button', { name: 'Check account' }))
  const save = flow === 'add' ? 'Add kchen-dev' : 'Yes, claim kchen-dev'
  await actor.click(await form.findByRole('button', { name: save }))
  expect(await form.findByRole('alert')).toHaveTextContent('changed since you checked it')
  expect(form.queryByRole('button', { name: save })).not.toBeInTheDocument()
  expect(writes).toBe(1)
  await actor.click(form.getByRole('button', { name: 'Check again' }))
  expect(await form.findByText(/GitHub account 48213908/)).toBeVisible()
  await actor.click(form.getByRole('button', { name: save }))
  await waitFor(() => expect(calls.filter(({ method }) => method === 'POST').at(-1))
    .toMatchObject({ body: { github_user_id: 48213908 } }))
})

it.each(['add', 'claim'] as const)('discards the previous preview when the login is edited (%s)', async (flow) => {
  auth.mode = flow === 'claim' ? 'emergency_key' : 'session'
  const replacement = { ...account, github_user_id: 48213908, login: 'other-login', name: 'Other Account' }
  const calls = serve((call) => {
    if (call.path === 'users/github/kchen-dev') return json(account)
    if (call.path === 'users/github/other-login') return json(replacement)
  })
  const actor = show()
  if (flow === 'add') await actor.click(screen.getByRole('button', { name: 'Add user' }))
  const form = within(flow === 'claim'
    ? await screen.findByRole('region', { name: 'Claim your GitHub login' }) : screen.getByRole('dialog'))
  const login = form.getByRole('textbox', { name: /GitHub login/i })
  await actor.type(login, account.login)
  await actor.click(form.getByRole('button', { name: 'Check account' }))
  expect(await form.findByText(/GitHub account 48213907/)).toBeVisible()

  await actor.clear(login)
  await actor.type(login, replacement.login)
  expect(form.queryByText(/GitHub account 48213907/)).not.toBeInTheDocument()
  expect(form.queryByRole('button', { name: /(?:Add|Yes, claim) kchen-dev/ })).not.toBeInTheDocument()
  await actor.click(form.getByRole('button', { name: 'Check account' }))
  expect(await form.findByText(/GitHub account 48213908/)).toBeVisible()
  expect(calls.filter(({ path }) => path.startsWith('users/github/'))).toMatchObject([
    { method: 'GET', path: 'users/github/kchen-dev' },
    { method: 'GET', path: 'users/github/other-login' },
  ])
  expect(calls.some(({ method }) => method === 'POST')).toBe(false)
})

it('keeps the first admin fixed and saves another user’s role', async () => {
  const calls = serve((call) => call.method === 'PATCH' ? json({ ...member, role: 'admin' }) : undefined)
  const actor = show()
  await screen.findAllByText('Fixed')
  expect(screen.queryByRole('button', { name: 'Edit Director' })).not.toBeInTheDocument()
  await actor.click(screen.getAllByRole('button', { name: 'Edit mpatel' })[0])
  const dialog = within(screen.getByRole('dialog'))
  await actor.selectOptions(dialog.getByRole('combobox', { name: 'Role' }), 'admin')
  await actor.click(dialog.getByRole('button', { name: 'Save' }))
  await waitFor(() => expect(calls.find(({ method }) => method === 'PATCH')).toMatchObject({ path: 'users/2', body: { role: 'admin' } }))
})
