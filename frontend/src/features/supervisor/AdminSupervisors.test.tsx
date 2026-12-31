import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { Permissions } from '@/features/auth/usePermissions'
import { resetFactoryReads } from '@/features/factory/reads'
import { SupervisorPage } from './SupervisorPage'
import type { SupervisorSession } from './types'

const auth = vi.hoisted(() => ({
  mode: 'session' as Permissions['mode'], role: 'admin' as Permissions['role'], canAct: () => true,
}))
const openFixtureTerminal = vi.hoisted(() => vi.fn())
vi.mock('@/features/auth/usePermissions', () => ({ usePermissions: () => auth }))
vi.mock('./SupervisorTerminal', () => ({
  SupervisorTerminal: ({ session }: { session: SupervisorSession }) => {
    openFixtureTerminal(session.id, session.my_role)
    return <section aria-label="Supervisor terminal">{session.my_role === 'watch' ? 'Watch only' : 'Personal terminal'}</section>
  },
}))

const session: SupervisorSession = {
  id: 21, actor_id: 3, owner_user_id: 1, preset_id: 5, scope_id: 7, provider: 'claude-code', model: null, effort: null,
  state: 'running', created_at: '', started_at: null, ended_at: null, end_reason: null, my_role: 'watch', can_restart: false, can_resume: false,
}
const users = [{ id: 1, display_name: 'Mina Patel' }, { id: 2, display_name: 'Kai Chen' }]
const unowned = { id: 34, display_name: 'Release helper', last_used_at: null }

function show(refusal?: string, stop?: { status: number; body: unknown; then?: SupervisorSession['state'] }, serves?: SupervisorSession['serves']) {
  let assigned = false
  let state = session.state
  const calls: { path: string; method: string; body: RequestInit['body'] }[] = []
  vi.stubGlobal('fetch', vi.fn(async (resource: string, options?: RequestInit) => {
    const url = new URL(resource, 'http://localhost')
    const path = url.pathname.replace('/api/v1/', '')
    const method = options?.method ?? 'GET'
    calls.push({ path, method, body: options?.body })
    if (path === 'supervisor-sessions') return Response.json([
      { ...session, state, serves },
      { ...session, id: 22, preset_id: 6, owner_user_id: 2, my_role: 'type', serves },
      { ...session, id: 23, preset_id: 7, state: 'stopped' },
    ])
    if (path === 'supervisor-sessions/21/stop' && stop) {
      state = stop.then ?? state
      return Response.json(stop.body, { status: stop.status })
    }
    if (path.startsWith('supervisor-sessions/')) return Response.json({ ...session, waiting_input: null })
    if (path === 'users') return Response.json(users)
    if (path === 'agent-teams/presets') return Response.json({ presets: [
      { id: 5, name: 'Release' }, { id: 6, name: 'Clients' }, { id: 7, name: 'Docs' },
    ] })
    if (path === 'external/agent-mail/actors/unowned-supervisors') return Response.json(assigned ? [] : [unowned])
    if (path === 'external/agent-mail/actors/34/owner' && method === 'PUT') {
      if (refusal) return Response.json({ detail: refusal }, { status: 409 })
      assigned = true
      return new Response(null, { status: 204 })
    }
    return Response.json({})
  }))
  const user = userEvent.setup()
  render(<MemoryRouter><SupervisorPage /></MemoryRouter>)
  return { calls, user }
}

beforeEach(() => { auth.role = 'admin'; openFixtureTerminal.mockClear() })
afterEach(() => { cleanup(); resetFactoryReads(); vi.unstubAllGlobals() })

it('shows every running Supervisor with its owner and opens only a watch ticket from the admin list', async () => {
  const { user } = show()
  const admin = await screen.findByRole('region', { name: 'Every Supervisor' })
  expect(await within(admin).findByText(/Mina Patel/)).toBeInTheDocument()
  expect(within(admin).getByText(/Kai Chen/)).toBeInTheDocument()
  expect(within(admin).queryByText(/Docs Supervisor/)).toBeNull()
  expect(openFixtureTerminal).not.toHaveBeenCalled()
  await user.click(within(admin).getByRole('button', { name: 'Watch Clients Supervisor' }))
  expect(openFixtureTerminal).toHaveBeenLastCalledWith(22, 'watch')
  expect(await screen.findByRole('region', { name: 'Supervisor terminal' })).toHaveTextContent('Watch only')
})

it.each([
  { serves: [], label: 'Serves', own: 'no team', row: 'serves no team' },
  { serves: [7], label: 'Serves', own: 'Docs', row: 'serves Docs' },
  { serves: [5, 7], label: 'Serves', own: 'Release, Docs', row: 'serves Release, Docs' },
  { serves: undefined, label: 'Launched for', own: 'Clients', row: 'launched for Release' },
  { serves: null, label: 'Launched for', own: 'Clients', row: 'launched for Release' },
  { serves: [99], label: 'Serves', own: 'Team #99', row: 'serves Team #99' },
])('shows $row with the corresponding owner card fact', async ({ serves, label, own, row }) => {
  show(undefined, undefined, serves)
  const admin = await screen.findByRole('region', { name: 'Every Supervisor' })
  expect(await within(admin).findByText(`Mina Patel · Claude Code · ${row}`)).toBeInTheDocument()
  const card = await screen.findByRole('region', { name: 'Supervisor status: Your Supervisor' })
  expect(within(card).getByText(label).nextElementSibling?.textContent).toBe(own)
})

it.each([
  ['stops at once', { status: 200, body: { ...session, state: 'stopped' }, then: 'stopped' }, null, null],
  ['is still stopping', { status: 200, body: { ...session, state: 'stopping' }, then: 'stopping' }, 'Stopping', null],
  ['is refused', { status: 409, body: { detail: 'supervisor_identity_unproven' } }, 'Running', 'The factory could not confirm this Supervisor'],
] as const)("asks before an admin stops another person's Supervisor, which %s", async (_, answer, badge, refusal) => {
  const { user, calls } = show(undefined, answer)
  const admin = await screen.findByRole('region', { name: 'Every Supervisor' })
  await within(admin).findByText(/Mina Patel/)
  expect(within(admin).queryByRole('button', { name: /Stop Clients Supervisor/ })).toBeNull() // the admin's own
  await user.click(within(admin).getByRole('button', { name: 'Stop Release Supervisor of Mina Patel' }))
  const posts = () => calls.filter(({ method }) => method === 'POST').map(({ path }) => path)
  const dialog = screen.getByRole('alertdialog', { name: 'Stop the Supervisor of Mina Patel?' })
  expect(dialog).toHaveTextContent('Only Mina Patel can start it again')
  expect(posts()).toEqual([])
  await user.click(within(dialog).getByRole('button', { name: 'Stop Supervisor' }))
  await waitFor(() => expect(posts()).toEqual(['supervisor-sessions/21/stop']))
  await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
  if (badge) expect(within(within(admin).getByText('Release Supervisor').closest('li')!).getByText(badge)).toBeInTheDocument()
  else await waitFor(() => expect(within(admin).queryByText('Release Supervisor')).toBeNull())
  if (refusal) expect(await screen.findByText(refusal)).toBeInTheDocument()
})

it('assigns the selected owner using the S1a route and rereads the inventory', async () => {
  const { user, calls } = show()
  const panel = await screen.findByRole('region', { name: 'Supervisors with no owner' })
  const owner = await within(panel).findByRole('combobox', { name: 'Owner for Release helper' })
  await waitFor(() => expect(within(owner).getByRole('option', { name: 'Kai Chen' })).toBeInTheDocument())
  await user.selectOptions(owner, '2')
  await user.click(within(panel).getByRole('button', { name: 'Assign' }))
  expect(await within(panel).findByText('Every Supervisor has an owner.')).toBeInTheDocument()
  expect(calls.filter(({ method }) => method === 'PUT')).toEqual([
    { path: 'external/agent-mail/actors/34/owner', method: 'PUT', body: '{"user_id":2}' },
  ])
})

it.each([
  ['admin_required', 'An admin must assign the owner'],
  ['User not found', 'That user is unavailable'],
  ['supervisor_actor_missing', 'That Supervisor is unavailable'],
  ['browser_actor_not_assignable', 'This browser identity cannot own a Supervisor'],
  ['actor_owned_by_other_user', 'Another user already owns this Supervisor'],
  ['actor_bound_to_other_users_team', 'Choose a Director of every team this Supervisor serves'],
])('maps %s to fixed assignment text', async (code, message) => {
  const { user } = show(code)
  const panel = await screen.findByRole('region', { name: 'Supervisors with no owner' })
  const owner = await within(panel).findByRole('combobox', { name: 'Owner for Release helper' })
  await waitFor(() => expect(within(owner).getByRole('option', { name: 'Kai Chen' })).toBeInTheDocument())
  await user.selectOptions(owner, '2')
  await user.click(within(panel).getByRole('button', { name: 'Assign' }))
  expect(await within(panel).findByText(message)).toBeInTheDocument()
  expect(within(panel).queryByText(code)).toBeNull()
})

it('keeps admin panels and their data requests away from a non-admin', async () => {
  auth.role = 'member'
  const { calls } = show()
  expect(await screen.findByRole('region', { name: 'Supervisors you can watch' })).toBeInTheDocument()
  expect(screen.queryByRole('region', { name: 'Every Supervisor' })).toBeNull()
  expect(screen.queryByRole('region', { name: 'Supervisors with no owner' })).toBeNull()
  expect(calls.some(({ path }) => path === 'users' || path.includes('unowned-supervisors'))).toBe(false)
})
