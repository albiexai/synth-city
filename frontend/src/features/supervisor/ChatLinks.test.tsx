import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { resetFactoryReads } from '@/features/factory/reads'
import { SUPERVISOR_ERRORS } from './errors'
import { SupervisorPage } from './SupervisorPage'
import type { ChatLink, SupervisorSession } from './types'

const ME = 1
const auth = vi.hoisted(() => ({ mode: 'session', role: 'member', canAct: () => true }))
vi.mock('@/features/auth/usePermissions', () => ({ usePermissions: () => auth }))
vi.mock('@/features/auth/useSession', () => ({ useAuthState: () => ({ me: { user_id: 1 } }) }))
vi.mock('./SupervisorTerminal', () => ({ SupervisorTerminal: () => null }))

const CODE = 'link-7QK4M2XR'
const WATCHED = 'Admins, and Directors of every team this Supervisor serves, can watch its terminal. Your conversation is visible there.'
const SHARED_FILES = 'Every agent on this factory’s shared system account, including other people’s Supervisors, can open this chat’s files.'
const STAYS = 'This link does not expire. Signing out everywhere does not remove it.'
const ASKS = 'Each chat answer needs a permission in the Supervisor’s terminal, unless your own settings already allow it.'
const FRESH = 'Chat needs a fresh start. This Supervisor was started before chat was available, or continues an old conversation.'

const session = (over: Partial<SupervisorSession> = {}): SupervisorSession => ({
  id: 5, actor_id: 9, owner_user_id: ME, preset_id: 7, scope_id: 21, provider: 'claude-code', model: null, effort: null, state: 'running',
  created_at: '2026-12-27T07:40:00Z', started_at: '2026-12-27T07:42:00Z', ended_at: null, end_reason: null, my_role: 'type',
  can_restart: true, can_resume: true, chat_ready: true, ...over,
})
// The server sends the chat id to its owner. The page must not show it.
const link = (over: Partial<ChatLink> & { chat_id?: string } = {}) => ({
  id: 31, channel: 'slack', actor_id: 9, owner_user_id: ME, linked_at: '2026-12-26T09:00:00Z', receives_unprompted: true, serves_team: true,
  chat_id: 'D0-own-chat', ...over,
})
interface World { rows: SupervisorSession[]; links: ReturnType<typeof link>[]; setUp: boolean }
type Call = { method: string; path: string; body?: unknown }

function show(over: Partial<World> = {}, handler: (call: Call) => Response | Promise<Response> | undefined = () => undefined) {
  const world: World = { rows: [session()], links: [], setUp: true, ...over }
  const calls: Call[] = []
  let held: Promise<Response> | undefined  // the next answer about the links
  vi.stubGlobal('fetch', vi.fn(async (resource: string, options?: RequestInit) => {
    const path = new URL(resource, 'http://localhost').pathname.replace('/api/v1/', '')
    const call: Call = { method: options?.method ?? 'GET', path, ...(typeof options?.body === 'string' ? { body: JSON.parse(options.body) } : {}) }
    calls.push(call)
    const answer = handler(call)
    if (answer) return answer
    if (path === 'supervisor-sessions') return Response.json(world.rows)
    if (path === 'conversation/links') { const answer = held ?? Response.json(world.links); held = undefined; return answer }
    if (path === 'conversation/channels') return Response.json([{ channel: 'slack', set_up: world.setUp, connected: world.setUp }])
    if (path === 'conversation/link-codes') return Response.json({ code: CODE, expires_at: new Date(Date.now() + 600_000).toISOString() }, { status: 201 })
    if (path === 'agent-teams/presets') return Response.json({ presets: [{ id: 7, name: 'Core team' }] })
    if (path === 'users') return Response.json([{ id: ME, display_name: 'Mina Patel' }, { id: 2, display_name: 'Kai Chen' }])
    if (path.endsWith('unowned-supervisors')) return Response.json([])
    if (call.method === 'DELETE') { world.links = world.links.filter((row) => path !== `conversation/links/${row.id}`); return new Response(null, { status: 204 }) }
    return Response.json({})
  }))
  const actor = userEvent.setup({ advanceTimers: (ms) => { if (vi.isFakeTimers()) vi.advanceTimersByTime(ms) } })
  render(<MemoryRouter><SupervisorPage /></MemoryRouter>)
  const holdLinks = () => { let release!: (answer: Response) => void; held = new Promise((done) => { release = done }); return release }
  return { world, actor, holdLinks, writes: () => calls.filter((call) => call.method !== 'GET') }
}
const twoSupervisors = ({ path, body }: Call) => path === 'conversation/link-codes' && !(body as { actor_id?: number }).actor_id
  ? Response.json({ detail: { code: 'conversation_choose_supervisor', supervisors: [
    { actor_id: 9, teams: [{ id: 7, name: 'Core team' }] }, { actor_id: 12, teams: [{ id: 8, name: 'Docs' }, { id: 11, name: 'Web' }] },
  ] } }, { status: 409 }) : undefined
const card = () => screen.findByRole('region', { name: 'Supervisor status: Your Supervisor' })
const section = () => screen.findByRole('region', { name: 'Chat' })
async function openDialog(actor: ReturnType<typeof userEvent.setup>) {
  await actor.click(await within(await section()).findByRole('button', { name: 'Link a chat' }))
  return screen.findByRole('dialog', { name: 'Link a chat' })
}
const askForCode = async (actor: ReturnType<typeof userEvent.setup>, dialog: HTMLElement, name = 'Show the code') =>
  actor.click(within(dialog).getByRole('button', { name }))

beforeEach(() => { auth.role = 'member' })
afterEach(() => { cleanup(); resetFactoryReads(); vi.unstubAllGlobals(); vi.useRealTimers() })

it('shows the terminal and shared file warnings before the code', async () => {
  const { actor, writes } = show()
  const dialog = await openDialog(actor)
  expect(dialog).toHaveTextContent(WATCHED)
  expect(dialog).toHaveTextContent(SHARED_FILES)
  expect(dialog).toHaveTextContent(STAYS)
  expect(writes()).toEqual([])

  await askForCode(actor, dialog)
  expect(await within(dialog).findByText(CODE)).toBeInTheDocument()
  expect(dialog).toHaveTextContent(WATCHED)
  expect(dialog).toHaveTextContent(SHARED_FILES)
  expect(writes()).toEqual([{ method: 'POST', path: 'conversation/link-codes', body: { channel: 'slack' } }])
  await actor.click(within(dialog).getByRole('button', { name: 'Copy' }))
  expect(await navigator.clipboard.readText()).toBe(CODE)
})

it('asks which Supervisor only when there are two', async () => {
  const { actor, writes } = show({ rows: [session({ chat_ready: false })] }, twoSupervisors)
  const dialog = await openDialog(actor)
  expect(within(dialog).queryByLabelText('Supervisor')).toBeNull()
  expect(dialog).toHaveTextContent(FRESH)

  await askForCode(actor, dialog)
  await actor.selectOptions(await within(dialog).findByLabelText('Supervisor'), 'Serves Docs, Web')
  // Actor 9 needs the fresh start, and actor 12 was chosen. The card says nothing, because no chat is linked.
  expect(document.body).not.toHaveTextContent(FRESH)
  expect(within(dialog).queryByText(CODE)).toBeNull()
  await askForCode(actor, dialog)
  expect(await within(dialog).findByText(CODE)).toBeInTheDocument()
  expect(writes().at(-1)?.body).toEqual({ channel: 'slack', actor_id: 12 })
})

it.each([
  ['the mode Ask in the terminal', { permission_mode: 'ask' }, true], ['a session without a recorded mode', {}, true],
  ['another mode', { permission_mode: 'unattended' }, false], ['a Supervisor that has ended', { permission_mode: 'ask', state: 'stopped' }, false],
  ['the Supervisor of another person', { permission_mode: 'ask', owner_user_id: 2 }, false],
] as const)('says that each answer needs a permission: %s', async (_, over, says) => {
  auth.role = 'admin'  // An admin's list has every Supervisor.
  const { actor } = show({ rows: [session({ ...over })] })
  const dialog = await openDialog(actor)
  expect(dialog.textContent?.includes(ASKS)).toBe(says)
})

it('says it for the chosen Supervisor only', async () => {
  const { actor } = show({ rows: [session({ permission_mode: 'unattended' }), session({ id: 6, actor_id: 12, permission_mode: 'ask' })] }, twoSupervisors)
  const dialog = await openDialog(actor)
  expect(dialog).toHaveTextContent(ASKS)  // Nobody has chosen yet, and one of them asks.
  await askForCode(actor, dialog)
  await within(dialog).findByLabelText('Supervisor')
  expect(dialog).not.toHaveTextContent(ASKS)
  await actor.selectOptions(within(dialog).getByLabelText('Supervisor'), 'Serves Docs, Web')
  expect(dialog).toHaveTextContent(ASKS)
})

it('shows a new code after expiry', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  let made = 0
  const { actor } = show({}, ({ path }) => path === 'conversation/link-codes'
    ? Response.json({ code: `link-CODE000${++made}`, expires_at: new Date(Date.now() + 600_000).toISOString() }, { status: 201 }) : undefined)
  const dialog = await openDialog(actor)
  await askForCode(actor, dialog)
  expect(await within(dialog).findByText('link-CODE0001')).toBeInTheDocument()
  await act(() => vi.advanceTimersByTimeAsync(590_000))
  expect(within(dialog).getByText('link-CODE0001')).toBeInTheDocument()

  await act(() => vi.advanceTimersByTimeAsync(11_000))
  expect(within(dialog).queryByText('link-CODE0001')).toBeNull()
  expect(dialog).toHaveTextContent('That code has expired.')
  await askForCode(actor, dialog, 'Show a new code')
  expect(await within(dialog).findByText('link-CODE0002')).toBeInTheDocument()
})

it('keeps the code out of storage and the address', async () => {
  const { actor, writes } = show()
  let dialog = await openDialog(actor)
  await askForCode(actor, dialog)
  await within(dialog).findByText(CODE)
  const kept = () => JSON.stringify([{ ...localStorage }, { ...sessionStorage }, window.location.href, window.history.state, document.cookie])
  expect(kept()).not.toContain(CODE)

  await actor.keyboard('{Escape}')
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  dialog = await openDialog(actor)
  expect(within(dialog).queryByText(CODE)).toBeNull()
  expect(document.body).not.toHaveTextContent(CODE)
  expect(kept()).not.toContain(CODE)
  expect(writes()).toHaveLength(1)
})

it('asks for no code after the dialog was closed', async () => {
  const { actor, writes, holdLinks } = show()
  const dialog = await openDialog(actor)
  const release = holdLinks()
  await askForCode(actor, dialog)
  await actor.keyboard('{Escape}')
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  await act(async () => { release(Response.json([])) })
  expect(writes()).toEqual([])
})

it.each([1, 2])('says when the new chat is linked, and not for another one (%i Supervisors)', async (supervisors) => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const { actor, world, holdLinks } = show({ links: [link()] }, supervisors === 2 ? twoSupervisors : undefined)
  const dialog = await openDialog(actor)
  const linkThenCheck = async (id: number, actor_id: number) => {
    world.links = [...world.links, link({ id, actor_id, receives_unprompted: false })]
    await act(() => vi.advanceTimersByTimeAsync(3_100))
  }
  await askForCode(actor, dialog)
  if (supervisors === 2) {
    await actor.selectOptions(await within(dialog).findByLabelText('Supervisor'), 'Serves Docs, Web')
    await linkThenCheck(33, 12)  // also for the chosen one, but from before its code
    await askForCode(actor, dialog)
    await within(dialog).findByText(CODE)
    await linkThenCheck(34, 9)
    // The code expires, and the choice changes while a check for the old choice is still on its way.
    await act(() => vi.advanceTimersByTimeAsync(600_000))
    const release = holdLinks()
    await linkThenCheck(35, 12)
    await actor.selectOptions(within(dialog).getByLabelText('Supervisor'), 'Serves Core team')
    await act(async () => { release(Response.json(world.links)) })
    await askForCode(actor, dialog)
  }
  await act(() => vi.advanceTimersByTimeAsync(3_100))
  expect(within(dialog).getByText(CODE)).toBeInTheDocument()

  await linkThenCheck(36, 9)
  expect(await within(dialog).findByText('Your Slack chat is linked.')).toBeInTheDocument()
  expect(within(dialog).queryByText(CODE)).toBeNull()
  await actor.click(within(dialog).getByRole('button', { name: 'Done' }))
  await waitFor(async () => expect(within(await section()).getAllByRole('button', { name: 'Remove' })).toHaveLength(world.links.length))
})

it('remove asks first', async () => {
  // A member's answer has only their own chats. The page shows no other one either.
  const { actor, writes } = show({ links: [link(), link({ id: 40, owner_user_id: 2 })] })
  const chat = await section()
  expect(await within(chat).findByText('Messages it starts go here')).toBeInTheDocument()
  expect(screen.queryByRole('region', { name: 'Chats of other users' })).toBeNull()
  await actor.click(within(chat).getByRole('button', { name: 'Remove' }))
  let question = await screen.findByRole('alertdialog')
  expect(question).toHaveTextContent('Waiting messages and open requests of this chat end.')
  await actor.click(within(question).getByRole('button', { name: 'Cancel' }))
  expect(writes()).toEqual([])

  await actor.click(within(chat).getByRole('button', { name: 'Remove' }))
  question = await screen.findByRole('alertdialog')
  await actor.click(within(question).getByRole('button', { name: 'Remove' }))
  await waitFor(() => expect(within(chat).queryByRole('button', { name: 'Remove' })).toBeNull())
  expect(writes()).toEqual([{ method: 'DELETE', path: 'conversation/links/31' }])
})

it('a link without a team offers a new code', async () => {
  const { actor } = show({ links: [link({ serves_team: false })] })
  const chat = await section()
  expect(await within(chat).findByText("This chat's Supervisor no longer serves a team")).toBeInTheDocument()
  expect(within(chat).queryByText('Messages it starts go here')).toBeNull()
  await actor.click(within(chat).getByRole('button', { name: 'Get a new code' }))
  const dialog = await screen.findByRole('dialog', { name: 'Link a chat' })
  await askForCode(actor, dialog)
  expect(await within(dialog).findByText(CODE)).toBeInTheDocument()
})

it('an admin sees no chat id', async () => {
  auth.role = 'admin'
  const { actor, writes } = show({ links: [link(), link({ id: 40, owner_user_id: 2, chat_id: 'D0-other-chat' })] })
  const others = await screen.findByRole('region', { name: 'Chats of other users' })
  expect(await within(others).findByText('Kai Chen')).toBeInTheDocument()
  expect(within(others).queryByText('Mina Patel')).toBeNull()
  expect(within(await section()).getAllByRole('button', { name: 'Remove' })).toHaveLength(1)
  expect(document.body).not.toHaveTextContent(/D0-/)
  await actor.click(within(others).getByRole('button', { name: 'Remove' }))
  await actor.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Remove' }))
  await waitFor(() => expect(writes()).toEqual([{ method: 'DELETE', path: 'conversation/links/40' }]))
})

it('a channel that is off explains itself', async () => {
  show({ setUp: false, links: [link({ serves_team: false })] })
  const chat = await section()
  expect(await within(chat).findByText('Slack is not set up on this factory. An admin can set it up.')).toBeInTheDocument()
  expect(within(chat).queryByRole('button', { name: 'Link a chat' })).toBeNull()
  expect(within(chat).queryByRole('button', { name: 'Get a new code' })).toBeNull()
  expect(within(chat).getByRole('button', { name: 'Remove' })).toBeEnabled()
})

it('asks for a fresh start when chat is not ready', async () => {
  let refuse = true
  const { actor, world, writes } = show({ rows: [session({ chat_ready: false })], links: [link()] }, ({ path }) => {
    if (path !== 'supervisor-sessions/5/restart') return undefined
    if (refuse) return Response.json({ detail: 'supervisor_stop_pending' }, { status: 409 })
    world.rows = [session({ id: 6 })]
    return Response.json(world.rows[0])
  })
  const dialog = await openDialog(actor)
  expect(dialog).toHaveTextContent(`${FRESH} The current Supervisor session stops and a fresh conversation starts.`)
  await actor.click(within(dialog).getByRole('button', { name: 'Start fresh' }))
  expect(await within(dialog).findByText(SUPERVISOR_ERRORS.supervisor_stop_pending.title)).toBeInTheDocument()

  await actor.keyboard('{Escape}')
  refuse = false
  expect(await card()).toHaveTextContent(FRESH)
  await actor.click(within(await card()).getByRole('button', { name: 'Start fresh' }))
  await waitFor(async () => expect(await card()).not.toHaveTextContent(FRESH))
  expect(await openDialog(actor)).not.toHaveTextContent(FRESH)
  expect(writes()).toEqual([1, 2].map(() => ({ method: 'POST', path: 'supervisor-sessions/5/restart', body: { mode: 'plain' } })))
})
