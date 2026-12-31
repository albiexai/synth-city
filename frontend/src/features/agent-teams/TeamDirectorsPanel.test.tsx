import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { resetFactoryReads } from '@/features/factory/reads'
import type { DirectorCredential } from '@/lib/authHeaders'
import type { AgentTeamPreset } from '@/types/agentTeams'
import type { FactoryUser, TeamDirector, TeamDirectors } from '@/types/users'
import { TeamDirectorsPanel } from './TeamDirectorsPanel'
import { TeamHeader } from './TeamHeader'
import { useTeamDirectors } from './useTeamDirectors'

const auth = vi.hoisted(() => ({
  mode: 'session' as 'session' | 'emergency_key',
  role: 'member' as 'member' | 'admin' | null,
  userId: 2 as number | null,
  directs: true,
  beforeWrite: null as (() => Promise<void>) | null,
}))
vi.mock('@/features/auth/usePermissions', () => ({
  usePermissions: () => ({
    mode: auth.mode,
    role: auth.role,
    canAct: () => auth.directs,
    whyNot: (holder: string) => {
      if (holder === 'team_director' && !auth.directs) return 'You are not a Director of this team.'
      if (holder === 'admin' && auth.role === 'member' && auth.mode === 'session') return 'Only an admin can do this.'
      return null
    },
  }),
}))
vi.mock('@/features/auth/useSession', () => ({
  useAuthState: () => ({ me: auth.userId === null ? null : { user_id: auth.userId } }),
}))

const date = '2026-12-01T10:00:00'
const preset = { id: 7, name: 'Core', created_at: date, updated_at: date, autonomy_enabled: false, slots: [] } as AgentTeamPreset
const director = (id: number, name: string, addedBy: number | null = 1): TeamDirector => ({
  user_id: id, display_name: name, added_at: date, added_by_user_id: addedBy,
})
const listedUser = (id: number, login: string, role: FactoryUser['role'] = 'member'): FactoryUser => ({
  id, github_login: login, display_name: login, github_user_id: id + 50, github_avatar_url: null,
  role, is_bootstrap: id === 1, directed_preset_ids: [], last_signed_in_at: null,
})
const bootstrap = listedUser(1, 'jdirector', 'admin')
const member = listedUser(2, 'mpatel')
const candidate = listedUser(3, 'arivera')
const admin = listedUser(4, 'sokafor', 'admin')
const removed = { ...listedUser(5, 'former-director'), removed_at: date }
const initialDirectors = [director(1, 'J Director', null), director(2, 'M Patel')]

type Call = { method: string; path: string; payload: unknown; session: string | null; key: string | null }
const json = (body: unknown, status = 200) => Response.json(body, { status })
const endpoint = 'agent-teams/presets/7/directors'

function serve(
  initial: TeamDirectors = { created_by_user_id: 1, directors: initialDirectors },
  handler: (call: Call) => Response | undefined = () => undefined,
) {
  let listing = initial
  const calls: Call[] = []
  vi.stubGlobal('fetch', vi.fn(async (resource: string, options?: RequestInit) => {
    const url = new URL(resource, 'http://localhost')
    const headers = new Headers(options?.headers)
    const call: Call = {
      method: options?.method ?? 'GET',
      path: url.pathname.replace(/^\/api\/v1\//, ''),
      payload: typeof options?.body === 'string' ? JSON.parse(options.body) : undefined,
      session: headers.get('X-Synth-City-User-Session'),
      key: headers.get('X-Synth-City-Operator-Token'),
    }
    calls.push(call)
    const answer = handler(call)
    if (answer) return answer
    if (call.path === 'users') return json([bootstrap, member, candidate, admin, removed])
    if (call.path === endpoint && call.method === 'GET') return json(listing)
    if (call.path === endpoint && call.method === 'POST') {
      const { user_id } = call.payload as { user_id: number }
      const user = [bootstrap, member, candidate, admin].find(({ id }) => id === user_id)!
      const created = director(user_id, user.display_name, auth.userId)
      listing = { ...listing, directors: [...listing.directors, created] }
      return json(created, 201)
    }
    if (call.path.startsWith(`${endpoint}/`) && call.method === 'DELETE') {
      const id = Number(call.path.split('/').at(-1))
      listing = { ...listing, directors: listing.directors.filter(({ user_id }) => user_id !== id) }
      return new Response(null, { status: 204 })
    }
    return json(null)
  }))
  return calls
}

async function withOperatorToken<T>(action: (credential: DirectorCredential) => Promise<T>) {
  await auth.beforeWrite?.()
  return action(auth.mode === 'session'
    ? { kind: 'session', token: 'synthetic-director-session' }
    : { kind: 'key', token: 'synthetic-director-key' })
}

function Harness() {
  const read = useTeamDirectors(preset.id)
  return <>
    <TeamHeader preset={preset} onEdit={() => {}} onDuplicate={() => {}} onPlan={() => {}} planDisabled onAutonomy={() => {}} directorRead={read} />
    <TeamDirectorsPanel presetId={preset.id} read={read} withOperatorToken={withOperatorToken} />
  </>
}

function show(path = '/teams/7#directors') {
  const actor = userEvent.setup()
  const tree = <MemoryRouter initialEntries={[path]}><Harness /></MemoryRouter>
  const { rerender } = render(tree)
  return { actor, rerender: () => rerender(<MemoryRouter initialEntries={[path]}><Harness /></MemoryRouter>) }
}

const panel = () => within(screen.getByRole('region', { name: 'Directors' }))
const writes = (calls: Call[]) => calls.filter(({ method }) => method === 'POST' || method === 'DELETE')

beforeEach(() => {
  Object.assign(auth, { mode: 'session', role: 'member', userId: 2, directs: true, beforeWrite: null })
  sessionStorage.clear()
  resetFactoryReads()
})
afterEach(() => {
  cleanup()
  resetFactoryReads()
  vi.unstubAllGlobals()
})

it('test_lists_directors_and_creator', async () => {
  serve({ created_by_user_id: 1, directors: [...initialDirectors, director(3, 'arivera'), director(4, 'sokafor')] })
  show()
  const link = await screen.findByRole('link', { name: 'View Directors' })
  expect(link).toHaveAttribute('href', '/teams/7#directors')
  expect(within(link).getByText('+1')).toBeInTheDocument()
  expect(within(screen.getByLabelText('Team: Core')).getByText('jdirector')).toBeVisible()
  expect(panel().getByText('mpatel')).toBeVisible()
  expect(panel().getByText('Added at upgrade to 4.5')).toBeVisible()
})

it.each([
  { creator: null, creatorText: 'before users existed', adder: 42, adderText: 'removed user' },
  { creator: 42, creatorText: 'removed user', adder: 5, adderText: 'removed user (former-director)' },
])('keeps historical creator and adder attribution ($creatorText)', async ({ creator, creatorText, adder, adderText }) => {
  serve({ created_by_user_id: creator, directors: [director(2, 'mpatel', adder)] })
  show()
  expect(await within(screen.getByLabelText('Team: Core')).findByText(creatorText)).toBeVisible()
  expect(panel().getByText(`Added by ${adderText}`, { exact: false })).toBeVisible()
})

it('test_add_director_from_picker_excludes_existing and removed users for an admin without directorship', async () => {
  Object.assign(auth, { role: 'admin', userId: 4, directs: false })
  const calls = serve()
  const { actor } = show()
  const picker = await panel().findByRole('combobox', { name: 'Add a Director' })
  expect(within(picker).queryByRole('option', { name: 'mpatel' })).not.toBeInTheDocument()
  expect(within(picker).queryByRole('option', { name: 'former-director' })).not.toBeInTheDocument()
  await actor.selectOptions(picker, '3')
  await actor.click(panel().getByRole('button', { name: 'Add' }))
  await waitFor(() => expect(writes(calls)).toEqual([
    expect.objectContaining({ method: 'POST', path: endpoint, payload: { user_id: 3 }, session: 'synthetic-director-session', key: null }),
  ]))
  expect(await panel().findByText('arivera', { selector: 'p' })).toBeVisible()
})

it('clears an ineligible selection and shows when no one else can be added', async () => {
  const calls = serve()
  const actor = userEvent.setup()
  const view = (directors: TeamDirector[]) => <MemoryRouter><TeamDirectorsPanel presetId={preset.id}
    read={{ listing: { created_by_user_id: 1, directors }, users: [bootstrap, member, candidate], error: null, refresh: () => {} }}
    withOperatorToken={withOperatorToken} /></MemoryRouter>
  const { rerender } = render(view(initialDirectors))
  const picker = panel().getByRole('combobox', { name: 'Add a Director' })
  await actor.selectOptions(picker, '3')
  expect(panel().getByRole('button', { name: 'Add' })).not.toHaveAttribute('aria-disabled')
  rerender(view([...initialDirectors, director(3, 'arivera')]))
  expect(picker).toHaveValue('')
  expect(within(picker).getByRole('option', { name: 'No one else to add' })).toBeInTheDocument()
  fireEvent.submit(picker.closest('form')!)
  expect(writes(calls)).toEqual([])
})

it('test_remove_director_confirms_then_calls_api', async () => {
  const calls = serve()
  const { actor } = show()
  const remove = await panel().findByRole('button', { name: 'Remove jdirector as a Director' })
  expect(remove).toHaveTextContent(/^Remove$/)
  await actor.click(remove)
  expect(writes(calls)).toEqual([])
  const dialog = within(screen.getByRole('dialog', { name: 'Remove jdirector as a Director?' }))
  await actor.click(dialog.getByRole('button', { name: 'Remove Director' }))
  await waitFor(() => expect(writes(calls)).toEqual([
    expect.objectContaining({ method: 'DELETE', path: `${endpoint}/1`, session: 'synthetic-director-session', key: null }),
  ]))
})

it.each([
  ['session', 2, /^Remove yourself$/, 'Remove yourself'],
  ['session', null, /^Remove mpatel as a Director$/, 'Remove'],
  ['emergency_key', 2, /^Remove mpatel as a Director$/, 'Remove'],
] as const)('labels the matching row only for a signed-in identity (%s, %s)', async (mode, userId, name, label) => {
  Object.assign(auth, { mode, userId })
  serve()
  show()
  const button = await panel().findByRole('button', { name })
  expect(button.textContent).toBe(label)
})

it('test_last_director_refusal_shown and keeps the assignment', async () => {
  const calls = serve({ created_by_user_id: 2, directors: [director(2, 'M Patel')] }, (call) =>
    call.method === 'DELETE' ? json({ detail: { code: 'last_team_director' } }, 409) : undefined)
  const { actor } = show()
  await actor.click(await panel().findByRole('button', { name: /^Remove yourself$/ }))
  const dialog = within(screen.getByRole('dialog', { name: 'Remove yourself as a Director?' }))
  expect(writes(calls)).toHaveLength(0)
  await actor.click(dialog.getByRole('button', { name: 'Remove myself' }))
  expect(await dialog.findByRole('alert')).toHaveTextContent('A team needs at least one Director')
  await actor.click(dialog.getByRole('button', { name: 'Cancel' }))
  expect(panel().getByText('mpatel', { exact: true })).toBeVisible()
})

it.each([
  ['session', 'admin', 4, true],
  ['session', 'admin', 1, false],
  ['session', 'member', 3, false],
  ['emergency_key', 'admin', 4, false],
  ['session', 'admin', null, false],
] as const)('test_add_me_shown_only_to_signed_in_non_director_admin (%s %s %s)', async (mode, role, userId, shown) => {
  Object.assign(auth, { mode, role, userId, directs: false })
  const calls = serve()
  const { actor } = show()
  await panel().findByText('mpatel', { exact: true })
  const button = panel().queryByRole('button', { name: 'Add yourself as a Director' })
  expect(button !== null).toBe(shown)
  if (button) {
    await actor.click(button)
    expect(await panel().findByText('sokafor', { selector: 'p' })).toBeVisible()
    expect(writes(calls)).toEqual([expect.objectContaining({ method: 'POST', payload: { user_id: 4 } })])
    expect(panel().queryByRole('button', { name: 'Add yourself as a Director' })).not.toBeInTheDocument()
  }
})

it.each([false, true])('a Director of the team sees the bootstrap director and actual assignments (extra: %s)', async (extra) => {
  serve({ created_by_user_id: null, directors: extra ? initialDirectors : [initialDirectors[0]] })
  const { actor } = show('/teams/7')
  if (!extra) {
    const manage = await panel().findByRole('button', { name: 'Manage Directors' })
    expect(manage).toHaveAttribute('aria-expanded', 'false')
    expect(panel().getByText('jdirector', { exact: true, selector: 'span' })).toBeVisible()
    await actor.click(manage)
    expect(manage).toHaveAttribute('aria-expanded', 'true')
  } else {
    expect(await panel().findByText('mpatel')).toBeVisible()
  }
  expect(panel().getByRole('combobox', { name: 'Add a Director' })).toBeVisible()
})

it('keeps an unassigned team compact and opens the controls from the header link', async () => {
  serve({ created_by_user_id: null, directors: [] })
  const { actor } = show('/teams/7')
  const manage = await panel().findByRole('button', { name: 'Manage Directors' })
  expect(manage).toHaveAttribute('aria-expanded', 'false')
  expect(panel().getByText('None assigned')).toBeVisible()
  await actor.click(screen.getByRole('link', { name: 'View Directors' }))
  expect(manage).toHaveAttribute('aria-expanded', 'true')
  expect(panel().getByText('No Directors assigned.')).toBeVisible()
  expect(panel().getByRole('combobox', { name: 'Add a Director' })).toBeVisible()
})

it('test_aria_disabled_action_does_nothing before and after the role changes', async () => {
  Object.assign(auth, { userId: 3, directs: false })
  const calls = serve()
  const { actor, rerender } = show()
  const remove = await panel().findByRole('button', { name: 'Remove mpatel as a Director' })
  const add = panel().getByRole('button', { name: 'Add' })
  const picker = panel().getByRole('combobox', { name: 'Add a Director' })
  const notice = panel().getByText('You are not a Director of this team.')
  expect(remove).toHaveAttribute('aria-disabled', 'true')
  expect(remove).toHaveAttribute('aria-describedby', notice.id)
  expect(add).toHaveAttribute('aria-disabled', 'true')
  fireEvent.change(picker, { target: { value: '3' } })
  expect(picker).toHaveValue('')
  fireEvent.click(remove)
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  auth.directs = true
  rerender()
  await actor.selectOptions(picker, '3')
  await actor.click(remove)
  auth.directs = false
  rerender()
  const confirm = screen.getByRole('button', { name: 'Remove Director' })
  expect(confirm).toHaveAttribute('aria-disabled', 'true')
  fireEvent.click(confirm)
  await actor.click(screen.getByRole('button', { name: 'Cancel' }))
  fireEvent.click(add)
  expect(writes(calls)).toEqual([])
})

it('rechecks directorship after the credential step before removing a Director', async () => {
  let resumeWrite!: () => void
  const awaitingCredential = new Promise<void>((resolve) => { resumeWrite = resolve })
  auth.beforeWrite = () => awaitingCredential
  const calls = serve()
  const { actor, rerender } = show()
  await actor.click(await panel().findByRole('button', { name: 'Remove jdirector as a Director' }))
  const dialog = screen.getByRole('dialog')
  await actor.click(within(dialog).getByRole('button', { name: 'Remove Director' }))
  expect(within(dialog).getByRole('button', { name: 'Removing…' })).toBeDisabled()
  auth.directs = false
  rerender()
  await act(async () => { resumeWrite(); await awaitingCredential })
  expect(writes(calls)).toEqual([])
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('You are not a Director of this team.')
})

it('reserves the Add yourself shortcut for admins even when the member directs the team', async () => {
  Object.assign(auth, { role: 'member', userId: 3, directs: true })
  serve()
  show()
  await panel().findByRole('combobox', { name: 'Add a Director' })
  expect(panel().queryByRole('button', { name: 'Add yourself as a Director' })).not.toBeInTheDocument()
})

const KEEPS_RUNNING = /serves only this team\. After the removal it serves no team, but it keeps running/
const STOP_TOO = 'Remove and stop the Supervisor'
type Fixture = { id: number; actor_id: number; owner_user_id: number; state: string; serves?: number[] | null }
const supervisor = (over: Partial<Fixture> = {}): Fixture => ({ id: 21, actor_id: 3, owner_user_id: 1, state: 'running', serves: [7], ...over })

/** The Supervisors change with the removal, as on the server: the team goes from the list of the removed person. */
function serveSupervisors(before: Fixture[] | Response, answer = () => json({ detail: 'x' }, 500), after: Partial<Fixture> = {}) {
  let rows = Array.isArray(before) ? before : []
  return serve(undefined, (call) => {
    if (call.method === 'DELETE') rows = rows.map((row) => ({ ...row, serves: row.serves?.filter((id) => id !== 7) ?? null, ...after }))
    if (call.path === 'supervisor-sessions') return Array.isArray(before) ? json(rows) : before
    if (call.path.endsWith('/stop')) return answer()
    return undefined
  })
}
const removeOther = async (actor: ReturnType<typeof userEvent.setup>, name: string | RegExp = 'Remove jdirector as a Director') => {
  await actor.click(await panel().findByRole('button', { name }))
  const dialog = screen.getByRole('dialog')
  await waitFor(() => expect(within(dialog).queryByText(/Reading/)).toBeNull())
  return within(dialog)
}

it.each([
  ['an admin', 'admin', 4, 'Remove jdirector as a Director', [supervisor()], KEEPS_RUNNING, true],
  ['a Director who is no admin', 'member', 2, 'Remove jdirector as a Director', [supervisor()], /Its owner or an admin can stop it/, false],
  ['the owner', 'member', 2, /^Remove yourself$/, [supervisor({ owner_user_id: 2 })], KEEPS_RUNNING, true],
  ['a second team', 'admin', 4, 'Remove jdirector as a Director', [supervisor({ serves: [7, 9] })], null, false],
  ['another person', 'admin', 4, 'Remove jdirector as a Director', [supervisor({ owner_user_id: 2 }), supervisor({ state: 'stopped', serves: null })], null, false],
  ['a Supervisor that starts now', 'admin', 4, 'Remove jdirector as a Director', [supervisor({ state: 'starting', serves: null })], /could not check/, false],
  ['a failed read', 'admin', 4, 'Remove jdirector as a Director', json({ detail: 'x' }, 500), /could not check/, false],
] as const)('says before a removal whether the Supervisor keeps running, and who may stop it: %s', async (_, role, userId, name, rows, text, offered) => {
  Object.assign(auth, { role, userId })
  const calls = serveSupervisors(rows as Fixture[] | Response)
  const { actor } = show()
  const dialog = await removeOther(actor, name)
  if (text) expect(dialog.getByText(text)).toBeInTheDocument()
  else expect(dialog.queryByText(/Supervisor/)).toBeNull()
  expect(dialog.queryByRole('button', { name: STOP_TOO }) !== null).toBe(offered)
  await actor.click(dialog.getByRole('button', { name: /^Remove (Director|myself)$/ }))
  await waitFor(() => expect(writes(calls).map(({ method }) => method)).toEqual(['DELETE'])) // no stop without the choice
})

it.each([
  ['stopped', {}, () => json({ state: 'stopped' }), 'The Supervisor is stopped.', 1],
  ['still stopping', {}, () => json({ state: 'stopping' }), 'The Supervisor is still stopping.', 1],
  ['refused', {}, () => json({ detail: 'supervisor_identity_unproven' }, 409), 'The Supervisor still runs, or its state is unknown.', 1],
  // The list that is read after the removal decides. Only an empty one says that no team is left.
  ['it serves another team by now', { serves: [9] }, undefined, 'The Supervisor now serves another team, so it was not stopped.', 0],
  ['its teams are null', { serves: null }, undefined, 'The Supervisor still runs, or its state is unknown.', 0],
  ['its teams are left out', { serves: undefined }, undefined, 'The Supervisor still runs, or its state is unknown.', 0],
] as const)('removes first, stops only without a team, and reports the real result: %s', async (_, after, answer, text, stops) => {
  Object.assign(auth, { role: 'admin', userId: 4 })
  const calls = serveSupervisors([supervisor()], answer, after as Partial<Fixture>)
  const { actor } = show()
  const dialog = await removeOther(actor)
  await actor.click(dialog.getByRole('button', { name: STOP_TOO }))
  const result = within(await screen.findByRole('dialog', { name: 'jdirector is removed as a Director' }))
  expect(result.getByText(text, { exact: false })).toBeInTheDocument()
  expect(result.getByRole('link', { name: 'Open the Supervisor page' })).toHaveAttribute('href', '/supervisor')
  expect(writes(calls).map(({ method }) => method)).toEqual(['DELETE', ...Array(stops).fill('POST')])
  await actor.click(result.getAllByRole('button', { name: 'Close' })[0])
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('stops nothing when the removal is refused', async () => {
  Object.assign(auth, { role: 'admin', userId: 4 })
  const calls = serve(undefined, (call) => call.method === 'DELETE' ? json({ detail: { code: 'last_team_director' } }, 409)
    : call.path === 'supervisor-sessions' ? json([supervisor()]) : undefined)
  const { actor } = show()
  const dialog = await removeOther(actor)
  await actor.click(dialog.getByRole('button', { name: STOP_TOO }))
  expect(await dialog.findByRole('alert')).toHaveTextContent('A team needs at least one Director')
  expect(writes(calls).map(({ method }) => method)).toEqual(['DELETE'])
})
