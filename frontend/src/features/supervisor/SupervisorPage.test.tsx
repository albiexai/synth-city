import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { resetFactoryReads } from '@/features/factory/reads'
import type { Permissions } from '@/features/auth/usePermissions'
import { DOC_PATHS, docsUrl } from '@/lib/constants'
import { SUPERVISOR_ERRORS } from './errors'
import { LaunchDialog } from './LaunchDialog'
import { SupervisorPage } from './SupervisorPage'
import type { SupervisorLaunchRequest, SupervisorSession, SupervisorSessionDetail, TeamSupervisor } from './types'

const auth = vi.hoisted(() => ({
  mode: 'session' as Permissions['mode'], role: 'member' as Permissions['role'], canAct: (() => true) as Permissions['canAct'], whyNot: () => null, refresh: async () => undefined,
}))
vi.mock('@/features/auth/usePermissions', () => ({ usePermissions: () => auth }))
vi.mock('./SupervisorTerminal', () => ({
  SupervisorTerminal: ({ session }: { session: SupervisorSession }) => <div data-testid="supervisor-terminal">{session.my_role}</div>,
}))

const TEAMS = [{ id: 7, name: 'Core team' }, { id: 11, name: 'Docs team' }]
const SCOPES: Record<number, { id: number; preset_id: number; repo_owner: string; repo_name: string }[]> = {
  7: [{ id: 21, preset_id: 7, repo_owner: 'albiexai', repo_name: 'synth-city' }, { id: 22, preset_id: 7, repo_owner: 'albiexai', repo_name: 'tools' }],
  11: [{ id: 31, preset_id: 11, repo_owner: 'albiexai', repo_name: 'docs' }],
}
// Fields the server must never put on the page: the fixture carries them so the page is shown not to render them.
const SECRETS = { pane_id: '%77-pane', pane_pid: 424242, checkout_path: '/srv/checkouts/secret-dir', harness_session_id: 'hs-9f3a-secret', ticket: 'ticket-xyz-secret', token: 'tok-abc-secret' }

function session(over: Partial<SupervisorSession> = {}): SupervisorSession {
  return {
    id: 5, actor_id: 9, owner_user_id: 1, preset_id: 7, scope_id: 21, provider: 'claude-code', model: 'opus-5.5', effort: null, state: 'running',
    created_at: '2026-12-16T07:40:00Z', started_at: '2026-12-16T07:42:00Z', ended_at: null, end_reason: null, my_role: 'type',
    can_restart: true, can_resume: true, ...SECRETS, ...over,
  } as SupervisorSession
}
type Call = { method: string; path: string; body: Record<string, unknown> | undefined; query?: string }
const json = (body: unknown, status = 200) => Response.json(body, { status })
const refuse = (code: string, status = 409) => json({ detail: code }, status)

/** The fake server. `rows` and `detail` can change between reads, as the factory's state does. */
function serve(world: { rows: SupervisorSession[]; waiting?: boolean; modes?: string[]; teams?: TeamSupervisor[] }, handler: (call: Call) => Response | Promise<Response> | undefined = () => undefined) {
  const calls: Call[] = []
  vi.stubGlobal('fetch', vi.fn(async (resource: string, options?: RequestInit) => {
    const url = new URL(resource, 'http://localhost')
    const call: Call = {
      method: options?.method ?? 'GET', path: url.pathname.replace(/^\/api\/v1\//, ''),
      body: typeof options?.body === 'string' ? JSON.parse(options.body) : undefined,
      ...(url.search ? { query: url.search } : {}),
    }
    calls.push(call)
    const answer = handler(call)
    if (answer) return answer
    if (call.path === 'supervisor-sessions' && call.method === 'GET') return json(world.rows)
    if (/^supervisor-sessions\/\d+$/.test(call.path)) {
      const row = world.rows.find((r) => `supervisor-sessions/${r.id}` === call.path)
      const detail: SupervisorSessionDetail = { ...row!, waiting_input: world.waiting ? { reason: 'decision', since: '2026-12-16T08:00:00Z' } : null }
      return json(detail)
    }
    if (call.path === 'agent-teams/presets') return json({ presets: TEAMS })
    if (call.path === 'supervisor-sessions/teams') return json({ checked_at: '2026-12-16T08:10:00Z', teams: world.teams ?? [] })
    const scopes = /^agent-teams\/presets\/(\d+)\/github-scopes$/.exec(call.path)
    if (scopes) return json({ scopes: SCOPES[Number(scopes[1])] })
    if (call.path === 'supervisor-sessions/launch-options') {
      const query = new URLSearchParams(call.query)
      const prefix = `${query.get('preset_id')}-${query.get('provider')}`
      return json({ default_model: `${prefix}-default`, default_effort: 'high', permission_modes: world.modes ?? ['unattended', 'ask'], team_models: [
        { model: `${prefix}-default`, slot_names: ['Leader'], selectable: true },
        { model: `${prefix}-worker`, slot_names: ['Builder', 'Reviewer'], selectable: true },
        { model: `${prefix}-other`, slot_names: ['Other platform'], selectable: false },
      ] })
    }
    if (/^providers\/[a-z-]+\/launch-options$/.test(call.path)) return json({ model_options: [{ value: 'gpt-5.5', label: 'Placeholder example' }] })
    return json({})
  }))
  return calls
}
const writes = (calls: Call[]) => calls.filter((call) => call.method !== 'GET')

const bound = (preset_id: number, supervisor_name: string, over: Partial<TeamSupervisor> = {}): TeamSupervisor => ({
  preset_id, team_name: TEAMS.find((team) => team.id === preset_id)!.name, supervisor_name, is_default: false, external: true,
  status: 'healthy', checked_at: '2026-12-16T08:00:00Z', next_check_at: '2026-12-16T08:30:00Z', taken: false, ...over,
})
const OUTSIDE = 'runs outside the factory, so there is no terminal, no chat, and no start or stop here'

function show() {
  const actor = userEvent.setup()
  render(<MemoryRouter initialEntries={['/supervisor']}><SupervisorPage /></MemoryRouter>)
  return actor
}

beforeEach(() => { auth.mode = 'session'; auth.role = 'member'; auth.canAct = () => true })
afterEach(() => {
  cleanup()
  resetFactoryReads()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it('shows Launch when you have no Supervisor, and builds the request from the dialog', async () => {
  const world = { rows: [] as SupervisorSession[] }
  const calls = serve(world, (call) => call.method === 'POST' ? json(session()) : undefined)
  const actor = show()

  expect(await screen.findByRole('heading', { name: 'You have no Supervisor yet' })).toBeInTheDocument()
  await actor.click(screen.getByRole('button', { name: 'Launch' }))
  const dialog = await screen.findByRole('dialog', { name: 'Launch your Supervisor' })
  await actor.selectOptions(within(dialog).getByLabelText('Team'), 'Docs team')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('31'))
  await actor.selectOptions(within(dialog).getByLabelText('Harness'), 'Codex CLI')
  expect(await within(dialog).findByRole('option', { name: 'Team default: 11-codex-cli-default (high)' })).toBeInTheDocument()
  expect(within(dialog).getByLabelText('Model')).toHaveAccessibleDescription("Team default follows the team's settings at launch. An explicit model is saved for Restart.")
  expect(within(dialog).getByRole('option', { name: '11-codex-cli-default (Leader)' })).toBeInTheDocument()
  expect(within(dialog).getByRole('option', { name: '11-codex-cli-other (Other platform) — different launch configuration' })).toBeDisabled()
  expect(within(dialog).queryByRole('option', { name: 'Placeholder example' })).toBeNull()
  await actor.selectOptions(within(dialog).getByLabelText('Model'), '11-codex-cli-worker (Builder, Reviewer)')
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))

  await waitFor(() => expect(writes(calls)).toHaveLength(1))
  expect(writes(calls)[0]).toEqual({
    method: 'POST', path: 'supervisor-sessions', body: { preset_id: 11, scope_id: 31, provider: 'codex-cli', model: '11-codex-cli-worker', permission_mode: 'unattended' },
  })
  expect(calls.some((call) => call.path.startsWith('providers/') && call.path.endsWith('/launch-options'))).toBe(false)
})

it.each([undefined, null, 'The host is low on memory. New work waits until this ends. You can start anyway.'])(
  'shows a warning of the host in the dialog, and launches in each case: %s', async (warning) => {
    serve({ rows: [] }, (call) => call.path === 'supervisor-sessions/launch-options'
      ? json({ default_model: null, default_effort: null, team_models: [], host_warning: warning }) : undefined)
    const actor = userEvent.setup()
    const onSubmit = vi.fn(async () => null)
    render(<LaunchDialog teams={TEAMS} loading={false} busy={false} onSubmit={onSubmit} onClose={() => undefined} />)
    const dialog = screen.getByRole('dialog')
    await within(dialog).findByRole('option', { name: 'Harness default' })
    expect(within(dialog).queryByText(/New work waits/)?.textContent).toBe(warning ?? undefined)
    await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
    expect(onSubmit).toHaveBeenCalledTimes(1)
  })

it('keeps the selected team and harness model options when an earlier read finishes late', async () => {
  let release: (response: Response) => void = () => undefined
  serve({ rows: [] }, (call) => call.path === 'supervisor-sessions/launch-options' && new URLSearchParams(call.query).get('preset_id') === '7'
    ? new Promise<Response>((done) => { release = done }) : undefined)
  const actor = userEvent.setup()
  const onSubmit = vi.fn(async () => null)
  render(<LaunchDialog teams={TEAMS} loading={false} busy={false} onSubmit={onSubmit} onClose={() => undefined} />)
  const dialog = screen.getByRole('dialog')
  await actor.selectOptions(within(dialog).getByLabelText('Team'), 'Docs team')
  await actor.selectOptions(within(dialog).getByLabelText('Harness'), 'Codex CLI')
  expect(await within(dialog).findByRole('option', { name: 'Team default: 11-codex-cli-default (high)' })).toBeInTheDocument()
  await act(async () => { release(json({ default_model: 'stale-model', default_effort: null, team_models: [{ model: 'stale-model', slot_names: ['Old'], selectable: true }] })) })
  expect(within(dialog).queryByRole('option', { name: /stale-model/ })).toBeNull()
  expect(within(dialog).getByLabelText('Model')).toHaveValue('')
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  expect(onSubmit).toHaveBeenCalledWith({ preset_id: 11, scope_id: 31, provider: 'codex-cli', model: null, permission_mode: 'unattended' })
})

it('keeps models from a different launch configuration visible but does not submit them', async () => {
  serve({ rows: [] })
  const actor = userEvent.setup()
  const onSubmit = vi.fn(async () => null)
  render(<LaunchDialog teams={TEAMS} loading={false} busy={false} onSubmit={onSubmit} onClose={() => undefined} />)
  const dialog = screen.getByRole('dialog')
  expect(await within(dialog).findByRole('option', { name: '7-claude-code-other (Other platform) — different launch configuration' })).toBeDisabled()
  const model = within(dialog).getByLabelText('Model')
  // An obsolete selection should also fall back to the default if the option becomes unavailable.
  fireEvent.change(model, { target: { value: '7-claude-code-other' } })
  expect(model).toHaveValue('')
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  expect(onSubmit).toHaveBeenCalledWith({ preset_id: 7, scope_id: 21, provider: 'claude-code', model: null, permission_mode: 'unattended' })
})

it('clears an explicit model when the harness changes and its team options cannot be read', async () => {
  serve({ rows: [] }, (call) => call.path === 'supervisor-sessions/launch-options' && new URLSearchParams(call.query).get('provider') === 'codex-cli'
    ? refuse('unavailable', 500) : undefined)
  const actor = userEvent.setup()
  const onSubmit = vi.fn(async () => null)
  render(<LaunchDialog teams={TEAMS} loading={false} busy={false} onSubmit={onSubmit} onClose={() => undefined} />)
  const dialog = screen.getByRole('dialog')
  await within(dialog).findByRole('option', { name: '7-claude-code-worker (Builder, Reviewer)' })
  await actor.selectOptions(within(dialog).getByLabelText('Model'), '7-claude-code-worker')
  await actor.selectOptions(within(dialog).getByLabelText('Harness'), 'Codex CLI')
  expect(await within(dialog).findByRole('option', { name: 'Harness default (team default unavailable)' })).toBeInTheDocument()
  expect(within(dialog).getByLabelText('Model')).toHaveValue('')
  expect(within(within(dialog).getByLabelText('Model')).getAllByRole('option')).toHaveLength(1)
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  expect(onSubmit).toHaveBeenCalledWith({ preset_id: 7, scope_id: 21, provider: 'codex-cli', model: null })
})

it('sends one request when Launch is clicked twice quickly', async () => {
  let release: (answer: Response) => void = () => undefined
  const calls = serve({ rows: [] }, (call) => call.method === 'POST' ? new Promise<Response>((done) => { release = done }) : undefined)
  const actor = show()
  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  const dialog = await screen.findByRole('dialog')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('21'))

  await actor.dblClick(within(dialog).getByRole('button', { name: 'Launch' }))
  expect(writes(calls)).toHaveLength(1)
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
  await act(async () => { release(json(session())) })
})

it('sends one request when two clicks land before the page draws the disabled button', async () => {
  const calls = serve({ rows: [session({ state: 'lost' })] }, (call) => call.method === 'POST' ? new Response(null, { status: 409 }) : undefined)
  show()
  const again = await screen.findByRole('button', { name: 'Restart' })

  // Both clicks run inside one batch, so the first one has not yet disabled the button when the second arrives.
  act(() => { fireEvent.click(again); fireEvent.click(again) })

  await waitFor(() => expect(writes(calls)).toHaveLength(1))
  await waitFor(() => expect(again).toBeEnabled())
  expect(writes(calls)).toHaveLength(1)
})

const STATES: [string, Partial<SupervisorSession>, boolean, string, string[]][] = [
  ['starting', { state: 'starting', started_at: null }, false, 'Starting', []],
  ['running', {}, false, 'Running', ['Restart', 'Stop']],
  ['waiting for input', {}, true, 'Waiting for input', ['Restart', 'Stop']],
  ['stopping', { state: 'stopping' }, false, 'Stopping', []],
  ['stopped', { state: 'stopped', ended_at: '2026-12-16T08:00:00Z' }, false, 'Stopped', ['Resume', 'Start fresh']],
  ['lost', { state: 'lost' }, false, 'Lost', ['Restart', 'Start fresh']],
  ['lost without a conversation', { state: 'lost', can_resume: false }, false, 'Lost', ['Restart']],
  ['failed', { state: 'failed', started_at: null, can_resume: false }, false, 'Launch failed', ['Restart']],
  ['stopped, team moved', { state: 'stopped', can_restart: false, can_resume: false }, false, 'Stopped', ['Launch with other settings']],
  ['lost, team moved', { state: 'lost', can_restart: false, can_resume: false }, false, 'Lost', ['Launch with other settings']],
  ['failed, team moved', { state: 'failed', can_restart: false, can_resume: false }, false, 'Launch failed', ['Launch with other settings']],
]
it.each(STATES)('renders the %s state with its text and controls', async (_name, over, waiting, badge, controls) => {
  serve({ rows: [session(over)], waiting })
  show()

  const card = await screen.findByRole('region', { name: 'Supervisor status: Your Supervisor' })
  expect(within(card).getByText(badge)).toBeInTheDocument()
  expect(within(card).getByText('Claude Code')).toBeInTheDocument()
  expect(within(card).getByText('Core team')).toBeInTheDocument()
  expect(within(card).getByText('You')).toBeInTheDocument()
  expect(within(card).queryAllByRole('button').map((button) => button.textContent)).toEqual(controls)
  if (over.state === 'lost') expect(within(card).getByText(over.can_restart === false
    ? 'The pane was lost; launch again.' : 'The pane was lost. Restart it with the same settings.')).toBeInTheDocument()
  // The launch form is offered once for each ended session, in the card or below it.
  expect(screen.queryAllByRole('button', { name: 'Launch with other settings' })).toHaveLength(['stopped', 'lost', 'failed'].includes(over.state ?? '') ? 1 : 0)
})

it('shows the own Supervisor first and lets the user switch to a watch-only terminal', async () => {
  serve({ rows: [
    session({ id: 9, owner_user_id: 2, preset_id: 11, provider: 'codex-cli', my_role: 'watch', serves: [11] }),
    session({ id: 4, state: 'stopped' }),
    session({ id: 6 }),
  ] })
  const actor = show()

  const card = await screen.findByRole('region', { name: 'Supervisor status: Your Supervisor' })
  expect(within(card).getByText('Running')).toBeInTheDocument()
  const list = screen.getByRole('region', { name: 'Supervisors you can watch' })
  expect(within(list).getAllByRole('listitem')).toHaveLength(1)
  expect(within(list).getByText('Docs team Supervisor')).toBeInTheDocument()
  expect(within(list).getByText('Codex CLI · serves Docs team')).toBeInTheDocument()
  expect(screen.getByTestId('supervisor-terminal')).toHaveTextContent('type')
  const watch = within(list).getByRole('button', { name: 'Watch' })
  expect(watch).toHaveAttribute('aria-pressed', 'false')
  await actor.click(watch)
  expect(watch).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByTestId('supervisor-terminal')).toHaveTextContent('watch')
  await actor.click(watch)
  expect(screen.getByTestId('supervisor-terminal')).toHaveTextContent('type')
  expect(screen.queryByText('Another user')).toBeNull()
})

it('calls the stop and restart routes of the own session', async () => {
  const world = { rows: [session()] }
  const calls = serve(world, (call) => {
    if (call.method !== 'POST') return undefined
    if (call.path.endsWith('/stop')) world.rows = [session({ state: 'stopped' })]
    return json(session())
  })
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Restart' }))
  await waitFor(() => expect(writes(calls)).toHaveLength(1))
  await actor.click(await screen.findByRole('button', { name: 'Stop' }))
  await waitFor(() => expect(writes(calls)).toHaveLength(2))
  await actor.click(await screen.findByRole('button', { name: 'Start fresh' }))
  await waitFor(() => expect(writes(calls)).toHaveLength(3))
  await actor.click(await screen.findByRole('button', { name: 'Resume' }))
  await waitFor(() => expect(writes(calls)).toHaveLength(4))

  expect(writes(calls)).toEqual([
    { method: 'POST', path: 'supervisor-sessions/5/restart', body: { mode: 'resume' } },
    { method: 'POST', path: 'supervisor-sessions/5/stop', body: undefined },
    { method: 'POST', path: 'supervisor-sessions/5/restart', body: { mode: 'plain' } },
    { method: 'POST', path: 'supervisor-sessions/5/restart', body: { mode: 'resume' } },
  ])
})

it.each([[true, 'resume'], [false, 'plain']])('restarts a lost Supervisor with its recorded settings (conversation: %s)', async (canResume, mode) => {
  const calls = serve({ rows: [session({ state: 'lost', can_resume: canResume })] }, (call) => call.method === 'POST' ? json(session()) : undefined)
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Restart' }))

  await waitFor(() => expect(writes(calls)).toEqual([{ method: 'POST', path: 'supervisor-sessions/5/restart', body: { mode } }]))
})

it('says why a restart is refused and offers the filled-in form when the team has moved', async () => {
  const world = { rows: [session({ state: 'lost', scope_id: 22 })] }
  serve(world, (call) => {
    if (call.method !== 'POST') return undefined
    world.rows = [session({ state: 'lost', scope_id: 22, can_restart: false, can_resume: false })]
    return refuse('supervisor_restart_unbound')
  })
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Restart' }))
  expect(await screen.findByRole('alert')).toHaveTextContent(SUPERVISOR_ERRORS.supervisor_restart_unbound.title)
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Restart' })).toBeNull())
  await actor.click(screen.getByRole('button', { name: 'Launch with other settings' }))

  const dialog = screen.getByRole('dialog', { name: 'Launch your Supervisor' })
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('22'))
})

it.each([[7, 22], [11, 31]])('launches a stopped Supervisor for team %s and scope %s with other settings', async (presetId, scopeId) => {
  const previous = session({ state: 'stopped', preset_id: presetId, scope_id: scopeId, provider: 'codex-cli', model: `${presetId}-codex-cli-worker`, effort: 'high' })
  const world = { rows: [previous] }
  const next = session({ id: 6, preset_id: presetId, scope_id: scopeId, provider: 'codex-cli', model: `${presetId}-codex-cli-default` })
  const calls = serve(world, (call) => {
    if (call.method === 'POST' && call.path === 'supervisor-sessions') { world.rows = [next, previous]; return json(next, 201) }
    return undefined
  })
  const actor = show()
  await actor.click(await screen.findByRole('button', { name: 'Launch with other settings' }))
  const dialog = screen.getByRole('dialog', { name: 'Launch your Supervisor' })
  await waitFor(() => expect(within(dialog).getByLabelText('Team')).toHaveValue(String(presetId)))
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue(String(scopeId)))
  expect(within(dialog).getByLabelText('Harness')).toHaveValue('codex-cli')
  await waitFor(() => expect(within(dialog).getByLabelText('Model')).toHaveValue(`${presetId}-codex-cli-worker`))
  await actor.selectOptions(within(dialog).getByLabelText('Model'), `${presetId}-codex-cli-default`)
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(writes(calls)).toHaveLength(1))
  expect(writes(calls)[0]).toEqual({ method: 'POST', path: 'supervisor-sessions', body: {
    preset_id: presetId, scope_id: scopeId, provider: 'codex-cli', model: `${presetId}-codex-cli-default`, permission_mode: 'ask',
  } })
  expect(await within(screen.getByRole('region', { name: 'Supervisor status: Your Supervisor' })).findByText('Running')).toBeInTheDocument()
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('recovers with a different model when Restart is refused after the Supervisor stops', async () => {
  const previous = session({ model: '7-claude-code-other' })
  const stopped = { ...previous, state: 'stopped', ended_at: '2026-12-16T08:00:00Z' } satisfies SupervisorSession
  const next = session({ id: 6, model: '7-claude-code-worker' })
  const world = { rows: [previous] }
  const calls = serve(world, (call) => {
    if (call.method !== 'POST') return undefined
    if (call.path.endsWith('/restart')) { world.rows = [stopped]; return refuse('supervisor_model_incompatible') }
    if (call.path === 'supervisor-sessions') { world.rows = [next, stopped]; return json(next, 201) }
    return undefined
  })
  const actor = show()
  await actor.click(await screen.findByRole('button', { name: 'Restart' }))
  expect(await screen.findByRole('alert')).toHaveTextContent(SUPERVISOR_ERRORS.supervisor_model_incompatible.title)
  expect(await within(screen.getByRole('region', { name: 'Supervisor status: Your Supervisor' })).findByText('Stopped')).toBeInTheDocument()
  await actor.click(screen.getByRole('button', { name: 'Launch with other settings' }))
  const dialog = screen.getByRole('dialog')
  expect(await within(dialog).findByRole('option', { name: '7-claude-code-other (Other platform) — different launch configuration' })).toBeDisabled()
  expect(within(dialog).getByLabelText('Model')).toHaveValue(previous.model)
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
  expect(writes(calls)).toHaveLength(1)
  await actor.selectOptions(within(dialog).getByLabelText('Model'), '7-claude-code-worker')
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(writes(calls)).toHaveLength(2))
  expect(writes(calls)[1]).toEqual({ method: 'POST', path: 'supervisor-sessions', body: {
    preset_id: 7, scope_id: 21, provider: 'claude-code', model: '7-claude-code-worker', permission_mode: 'ask',
  } })
  expect(await within(screen.getByRole('region', { name: 'Supervisor status: Your Supervisor' })).findByText('Running')).toBeInTheDocument()
  expect(screen.queryByRole('alert')).toBeNull()
})

it.each(['missing', 'unreadable'])('requires a new choice when the stored model is %s', async (state) => {
  let release: (response: Response) => void = () => undefined
  serve({ rows: [] }, (call) => call.path === 'supervisor-sessions/launch-options'
    ? new Promise<Response>((done) => { release = done }) : undefined)
  const actor = userEvent.setup()
  const onSubmit = vi.fn(async () => null)
  render(<LaunchDialog teams={TEAMS} initial={{ preset_id: 7, scope_id: 22, provider: 'codex-cli', model: 'retired-model' }}
    loading={false} busy={false} onSubmit={onSubmit} onClose={() => undefined} />)
  const dialog = screen.getByRole('dialog')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('22'))
  const model = within(dialog).getByLabelText('Model')
  expect(model).toHaveValue('retired-model')
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
  await act(async () => { release(state === 'missing' ? json({ default_model: 'current-model', default_effort: null, team_models: [{ model: 'current-model', slot_names: ['Leader'], selectable: true }] }) : refuse('unavailable', 500)) })
  expect(await within(dialog).findByRole('option', { name: 'retired-model (previous model, unavailable)' })).toBeDisabled()
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
  await actor.selectOptions(model, '')
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  expect(onSubmit).toHaveBeenCalledWith({ preset_id: 7, scope_id: 22, provider: 'codex-cli', model: null })
})

/** The launch form alone, with the modes that the factory allows. */
function openForm({ modes, initial, refused = false }: { modes?: string[]; initial?: SupervisorLaunchRequest; refused?: boolean } = {}) {
  serve({ rows: [], modes }, (call) => refused && call.path === 'supervisor-sessions/launch-options' ? refuse('unavailable', 500) : undefined)
  const onSubmit = vi.fn(async () => null)
  render(<LaunchDialog teams={TEAMS} initial={initial} loading={false} busy={false} onSubmit={onSubmit} onClose={() => undefined} />)
  const dialog = within(screen.getByRole('dialog'))
  const launch = async (actor: ReturnType<typeof userEvent.setup>) => {
    await waitFor(() => expect(dialog.getByLabelText('Repository')).toHaveValue('21'))
    await actor.click(dialog.getByRole('button', { name: 'Launch' }))
  }
  return { actor: userEvent.setup(), dialog, launch, onSubmit }
}
const BEFORE: SupervisorLaunchRequest = { preset_id: 7, scope_id: 21, provider: 'claude-code', model: null }

it.each([
  [['unattended', 'ask'], ['Work without asking', 'Ask in the terminal']],
  [['ask', 'full_access'], ['Ask in the terminal', 'Full access']],
])('offers only the modes the factory allows: %s', async (modes, labels) => {
  const { dialog } = openForm({ modes })
  const group = await dialog.findByRole('radiogroup', { name: 'When it needs permission' })
  const radios = within(group).getAllByRole('radio')
  expect(radios.map((radio) => (radio as HTMLButtonElement).labels?.[0]?.textContent)).toEqual(labels)
  expect(radios[0]).toBeChecked()
})

it('sends the chosen mode', async () => {
  const { actor, dialog, launch, onSubmit } = openForm()
  await dialog.findByRole('radiogroup')
  await launch(actor)
  expect(onSubmit).toHaveBeenLastCalledWith({ ...BEFORE, permission_mode: 'unattended' })
  await actor.click(dialog.getByLabelText('Ask in the terminal'))
  await launch(actor)
  expect(onSubmit).toHaveBeenLastCalledWith({ ...BEFORE, permission_mode: 'ask' })
})

it('keeps the mode when launching again', async () => {
  const calls = serve({ rows: [session({ state: 'stopped', model: null, permission_mode: 'ask' })] }, (call) => call.method === 'POST' ? json(session()) : undefined)
  const actor = show()
  await actor.click(await screen.findByRole('button', { name: 'Launch with other settings' }))
  const dialog = within(screen.getByRole('dialog'))
  expect(await dialog.findByRole('radio', { name: 'Ask in the terminal' })).toBeChecked()
  await waitFor(() => expect(dialog.getByLabelText('Repository')).toHaveValue('21'))
  await actor.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(writes(calls).map((call) => call.body)).toEqual([{ ...BEFORE, permission_mode: 'ask' }]))
})

it('asks for a new choice when the factory no longer allows the recorded mode', async () => {
  const { actor, dialog, launch, onSubmit } = openForm({ initial: { ...BEFORE, permission_mode: 'full_access' } })
  await dialog.findByRole('radiogroup')
  for (const radio of dialog.getAllByRole('radio')) expect(radio).not.toBeChecked()
  expect(dialog.getByText('This factory no longer allows “Full access”. Choose another mode to launch.')).toBeInTheDocument()
  expect(dialog.getByRole('button', { name: 'Launch' })).toBeDisabled()
  await actor.click(dialog.getByLabelText('Work without asking'))
  await launch(actor)
  expect(onSubmit).toHaveBeenCalledWith({ ...BEFORE, permission_mode: 'unattended' })
})

it.each([
  [undefined, "The choices could not be read. A launch uses the factory's default."],
  ['ask', 'The choices could not be read. A launch uses “Ask in the terminal”.'],
])('says which mode a launch uses when the choices cannot be read (recorded: %s)', async (recorded, text) => {
  const { actor, dialog, launch, onSubmit } = openForm({ initial: { ...BEFORE, permission_mode: recorded }, refused: true })
  expect(await dialog.findByText(text)).toBeInTheDocument()
  expect(dialog.queryByRole('radio')).toBeNull()
  await launch(actor)
  expect(onSubmit.mock.calls).toEqual([[{ ...BEFORE, permission_mode: recorded }]])
})

it('says for Claude Code that the mode is not a security barrier', async () => {
  const { dialog } = openForm()
  expect(await dialog.findByRole('radio', { name: 'Work without asking' })).toHaveAccessibleDescription(
    'It can use Mail, git, GitHub and its own checkout. Read-only commands also run. Everything else is refused, without a question. It does not load your own Claude settings, plugins or skills. This is not a security barrier: an allowed git or gh command can start other programs.')
  expect(dialog.getByRole('radio', { name: 'Ask in the terminal' })).toHaveAccessibleDescription(
    'It stops at each prompt until you answer. Chat messages wait too. Each chat answer needs a permission there. What your own settings already allow, and reads in its checkout, run without a prompt.')
})

it('says for Codex that it cannot commit', async () => {
  const { actor, dialog } = openForm({ modes: ['unattended', 'ask', 'full_access'] })
  await actor.selectOptions(dialog.getByLabelText('Harness'), 'Codex CLI')
  await waitFor(() => expect(dialog.getByRole('radio', { name: 'Work without asking' })).toHaveAccessibleDescription(
    'It can use Mail, GitHub and its own checkout, and it can reach the network. It cannot commit, stage changes or create a branch; it hands code changes to a builder.'))
  expect(dialog.getByRole('radio', { name: 'Ask in the terminal' })).toHaveAccessibleDescription(
    'It stops at each prompt until you answer. Chat messages wait too. Each chat answer needs a permission there. What your own settings already allow, and commands that only read, run without a prompt.')
  expect(dialog.getByRole('radio', { name: 'Full access' })).toHaveAccessibleDescription('Nothing is refused.')
})

it('links to the limits table', async () => {
  const { dialog } = openForm()
  expect(await dialog.findByRole('link', { name: 'About these limits' })).toHaveAttribute('href', docsUrl(DOC_PATHS.supervisorLimits))
})

it.each([
  ['ask for an older session', null, 'Ask in the terminal'], ['the mode of a session', 'unattended', 'Work without asking'],
])('shows %s', async (_name, permission_mode, label) => {
  serve({ rows: [session({ permission_mode })] })
  show()
  const card = await screen.findByRole('region', { name: 'Supervisor status: Your Supervisor' })
  expect(within(card).getByText('When it needs permission').nextSibling).toHaveTextContent(label)
})

const CODES = Object.keys(SUPERVISOR_ERRORS).filter((code) => code !== 'external_supervisor_recent' && code !== 'supervisor_session_active')
it.each(CODES)('maps the refusal %s to its fixed text and never shows the server text', async (code) => {
  serve({ rows: [session()] }, (call) => call.method === 'POST' ? json({ detail: code, message: 'RAW SERVER TEXT' }, 409) : undefined)
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Stop' }))

  const alert = await screen.findByRole('alert')
  expect(alert).toHaveTextContent(SUPERVISOR_ERRORS[code].title)
  if (SUPERVISOR_ERRORS[code].detail) expect(alert).toHaveTextContent(SUPERVISOR_ERRORS[code].detail)
  expect(document.body.textContent).not.toContain('RAW SERVER TEXT')
  expect(document.body.textContent).not.toContain(code)
})

it('offers Start fresh after a resume is refused, and sends the plain restart', async () => {
  let first = true
  const calls = serve({ rows: [session()] }, (call) => {
    if (call.method !== 'POST') return undefined
    if (first) { first = false; return refuse('supervisor_resume_unverified') }
    return json(session())
  })
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Restart' }))
  const alert = await screen.findByRole('alert')
  expect(alert).toHaveTextContent('The last conversation cannot be resumed')
  await actor.click(within(alert).getByRole('button', { name: 'Launch with other settings' }))
  const dialog = screen.getByRole('dialog')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('21'))
  expect(within(dialog).getByLabelText('Team')).toHaveValue('7')
  expect(within(dialog).getByLabelText('Harness')).toHaveValue('claude-code')
  expect(within(dialog).getByLabelText('Model')).toHaveValue('opus-5.5')
  await actor.click(within(dialog).getByRole('button', { name: 'Cancel' }))
  await actor.click(within(alert).getByRole('button', { name: 'Start fresh' }))

  await waitFor(() => expect(writes(calls)).toHaveLength(2))
  expect(writes(calls).map((call) => call.body)).toEqual([{ mode: 'resume' }, { mode: 'plain' }])
  await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
})

it('gives an unknown refusal code a generic text, not the code', async () => {
  serve({ rows: [session()] }, (call) => call.method === 'POST' ? json({ detail: 'some_new_internal_code' }, 500) : undefined)
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Stop' }))

  expect(await screen.findByRole('alert')).toHaveTextContent('The request was refused')
  expect(document.body.textContent).not.toContain('some_new_internal_code')
})

it('shows the running session when a launch is refused with supervisor_session_active', async () => {
  const world = { rows: [] as SupervisorSession[] }
  serve(world, (call) => {
    if (call.method !== 'POST') return undefined
    world.rows = [session()]
    return refuse('supervisor_session_active')
  })
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(screen.getByLabelText('Repository')).toHaveValue('21'))
  await actor.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))

  expect(await screen.findByRole('region', { name: 'Supervisor status: Your Supervisor' })).toBeInTheDocument()
  expect(screen.getByRole('alert')).toHaveTextContent('Your Supervisor is already running')
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('asks before it resends a launch with confirm_external_stopped after external_supervisor_recent', async () => {
  const calls = serve({ rows: [] }, (call) => call.method !== 'POST' ? undefined
    : call.body?.confirm_external_stopped ? json(session()) : refuse('external_supervisor_recent'))
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(screen.getByLabelText('Repository')).toHaveValue('21'))
  await screen.findByRole('radiogroup')
  await actor.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))

  const confirm = await screen.findByRole('alertdialog')
  expect(confirm).toHaveTextContent('Another Supervisor checked in recently')
  expect(writes(calls)).toHaveLength(1)
  expect(writes(calls)[0].body).not.toHaveProperty('confirm_external_stopped')
  await actor.click(within(confirm).getByRole('button', { name: 'I stopped it' }))

  await waitFor(() => expect(writes(calls)).toHaveLength(2))
  expect(writes(calls)[1].body).toEqual({ preset_id: 7, scope_id: 21, provider: 'claude-code', model: null, permission_mode: 'unattended', confirm_external_stopped: true })
  await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
})

// #2564: a failed launch step is named in failure_code; a step this page does not know keeps the detail text.
const REFUSED_LAUNCHES: [string, object, string][] = [
  ['a refusal', { detail: 'team_has_other_supervisor' }, 'A team you chose has another Supervisor'],
  ['an incompatible model', { detail: 'supervisor_model_incompatible' }, SUPERVISOR_ERRORS.supervisor_model_incompatible.title],
  ['a failed launch step', { detail: 'supervisor_launch_failed', failure_code: 'supervisor_trust_busy' }, SUPERVISOR_ERRORS.supervisor_trust_busy.title],
  ['an unknown launch step', { detail: 'supervisor_launch_failed', failure_code: 'supervisor_later_step' }, 'The Supervisor did not start'],
  ['a specific code with its step', { detail: 'supervisor_checkout_mismatch', failure_code: 'supervisor_checkout_failed' }, SUPERVISOR_ERRORS.supervisor_checkout_mismatch.title],
]
it.each(REFUSED_LAUNCHES)('shows %s inside the dialog and leaves it open', async (_name, body, text) => {
  serve({ rows: [] }, (call) => call.method === 'POST' ? json(body, 409) : undefined)
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(screen.getByLabelText('Repository')).toHaveValue('21'))
  await actor.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' }))

  expect(await within(screen.getByRole('dialog')).findByRole('alert')).toHaveTextContent(text)
})

it('shows the external and default Supervisors of the teams, each with its check-in state', async () => {
  serve({ rows: [], teams: [
    bound(7, 'Night watch', { status: 'late', next_check_at: '2026-12-16T08:05:00Z' }),
    bound(11, 'Fallback', { is_default: true }),
  ] })
  show()

  const section = await screen.findByRole('region', { name: 'External and default Supervisors' })
  const [late, fallback] = within(section).getAllByRole('listitem')
  expect(late).toHaveTextContent('Night watch')
  expect(late).toHaveTextContent('External Supervisor')
  expect(late).toHaveTextContent('Latecheck-in overdue by 5 min')
  expect(late).toHaveTextContent(`Last check-in: ${new Date('2026-12-16T08:00:00Z').toLocaleString()}`)
  expect(within(late).getByRole('link', { name: 'Core team' })).toHaveAttribute('href', '/teams/7')
  expect(fallback).toHaveTextContent('Default Supervisor, external')
  expect(fallback).toHaveTextContent('Healthychecked 10 min ago')
  expect(section).toHaveTextContent(OUTSIDE)
  expect(await screen.findByRole('heading', { name: 'You have no managed Supervisor' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Launch' })).toBeEnabled()
})

it.each([
  ['your own and an external one', [session()], bound(11, 'Night watch'), 'External Supervisor', true],
  ['a default one that the factory runs', [], bound(11, 'Fallback', { is_default: true, external: false }), 'Default Supervisor', false],
])('names the kind of each Supervisor: %s', async (_name, rows, row, kind, outside) => {
  serve({ rows, teams: [bound(7, 'Own', { external: false }), row] })
  show()

  const section = await screen.findByRole('region', { name: 'External and default Supervisors' })
  expect(within(section).getAllByRole('listitem')).toHaveLength(1)
  expect(section).toHaveTextContent(kind)
  expect(section.textContent!.includes(OUTSIDE)).toBe(outside)
})

it('offers no team while the teams read fails, also with an older answer, and recovers in the open dialog', async () => {
  let failing = true
  serve({ rows: [], teams: [bound(7, 'Night watch', { taken: true })] },
    (call) => failing && call.path === 'supervisor-sessions/teams' ? json({ detail: 'later' }, 500) : undefined)
  const actor = show()
  const readAgain = () => act(() => { document.dispatchEvent(new Event('visibilitychange')) })

  expect(await screen.findByRole('heading', { name: 'You have no managed Supervisor' })).toBeInTheDocument()
  await actor.click(screen.getByRole('button', { name: 'Launch' }))
  const dialog = await screen.findByRole('dialog')
  expect(dialog).toHaveTextContent('could not read which teams have a Supervisor')
  expect(within(dialog).queryByLabelText('Team')).toBeNull()
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()

  failing = false
  readAgain()
  await waitFor(() => expect(within(dialog).getByLabelText('Team')).toHaveValue('11'))
  failing = true
  readAgain()
  await waitFor(() => expect(within(dialog).queryByLabelText('Team')).toBeNull())
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
})

it('never moves a choice to another team or repository, and asks for a new one', async () => {
  const world = { rows: [] as SupervisorSession[], teams: [] as TeamSupervisor[] }
  const calls = serve(world, (call) => call.method === 'POST' ? json(session()) : undefined)
  const actor = show()
  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  const dialog = await screen.findByRole('dialog')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('21'))
  await actor.selectOptions(within(dialog).getByLabelText('Repository'), '22')

  world.teams = [bound(7, 'Night watch', { taken: true })]
  act(() => { document.dispatchEvent(new Event('visibilitychange')) })
  await waitFor(() => expect(within(dialog).getByLabelText('Team')).toHaveValue(''))
  expect(within(dialog).getByLabelText('Repository')).toHaveValue('')
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()

  await actor.selectOptions(within(dialog).getByLabelText('Team'), '11')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('31'))
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(writes(calls)[0]?.body).toMatchObject({ preset_id: 11, scope_id: 31 }))
})

it('asks for a repository when the recorded one is gone', async () => {
  serve({ rows: [] })
  render(<LaunchDialog teams={TEAMS} initial={{ preset_id: 7, scope_id: 99, provider: 'claude-code', model: null }}
    loading={false} busy={false} onSubmit={async () => null} onClose={() => {}} />)

  expect(await screen.findByRole('option', { name: 'Choose a repository' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Launch' })).toBeDisabled()
})

it('shows a team with another Supervisor as taken and starts on a free one', async () => {
  const calls = serve({ rows: [], teams: [bound(7, 'Night watch', { taken: true })] }, (call) => call.method === 'POST' ? json(session()) : undefined)
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  const dialog = await screen.findByRole('dialog')

  expect(await within(dialog).findByRole('option', { name: 'Core team (taken: Night watch)' })).toBeDisabled()
  expect(within(dialog).getByLabelText('Team')).toHaveValue('11')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('31'))
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(writes(calls)[0]?.body).toMatchObject({ preset_id: 11, scope_id: 31 }))
})

it('offers no form when another Supervisor has each of your teams', async () => {
  serve({ rows: [], teams: [bound(7, 'Night watch', { taken: true }), bound(11, 'Fallback', { taken: true })] })
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  const dialog = await screen.findByRole('dialog')

  await waitFor(() => expect(dialog).toHaveTextContent('Core team (taken: Night watch), Docs team (taken: Fallback)'))
  expect(within(dialog).queryByLabelText('Team')).toBeNull()
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
})

it('offers only the teams you direct, and says so when there is none', async () => {
  auth.canAct = () => false
  serve({ rows: [] })
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Launch' }))

  const dialog = await screen.findByRole('dialog')
  expect(dialog).toHaveTextContent('You are not a Director of any team yet')
  expect(within(dialog).queryByLabelText('Team')).toBeNull()
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
})

const LATE: [string, () => Response][] = [['the state from before the Stop', () => json([session()])], ['an error', () => json({ detail: 'late' }, 500)]]
it.each(LATE)('keeps the newer answer when a slower earlier read finishes after a Stop with %s', async (_name, late) => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const world = { rows: [session()] }
  let reads = 0
  let release: (answer: Response) => void = () => undefined
  const calls = serve(world, (call) => {
    if (call.method === 'GET' && call.path === 'supervisor-sessions' && ++reads === 2) return new Promise<Response>((done) => { release = done })
    if (call.method === 'POST') { world.rows = [session({ state: 'stopped' })]; return json(session({ state: 'stopped' })) }
    return undefined
  })
  const actor = userEvent.setup()
  render(<MemoryRouter initialEntries={['/supervisor']}><SupervisorPage /></MemoryRouter>)
  await screen.findByRole('button', { name: 'Stop' })
  // The second read, the 5 s poll, starts and waits.
  await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
  await waitFor(() => expect(reads).toBe(2))

  await actor.click(screen.getByRole('button', { name: 'Stop' }))
  expect(await screen.findByRole('button', { name: 'Resume' })).toBeInTheDocument()
  // The old poll now answers with the state from before the Stop.
  await act(async () => { release(late()) })

  expect(writes(calls)).toHaveLength(1)
  expect(screen.queryByRole('alert')).toBeNull()
  expect(screen.getByRole('button', { name: 'Resume' })).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull()
  expect(screen.getByText('Stopped')).toBeInTheDocument()
})

it('lets you launch when the dialog opens before the only team has arrived', async () => {
  let release: (answer: Response) => void = () => undefined
  const calls = serve({ rows: [] }, (call) => {
    if (call.path === 'agent-teams/presets') return new Promise<Response>((done) => { release = done })
    return call.method === 'POST' ? json(session()) : undefined
  })
  const actor = show()

  await actor.click(await screen.findByRole('button', { name: 'Launch' }))
  const dialog = await screen.findByRole('dialog')
  expect(dialog).toHaveTextContent('Reading your teams…')
  expect(dialog).not.toHaveTextContent('You are not a Director')
  await act(async () => { release(json({ presets: [TEAMS[0]] })) })

  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('21'))
  await screen.findByRole('radiogroup')
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(writes(calls)).toHaveLength(1))
  expect(writes(calls)[0].body).toEqual({ preset_id: 7, scope_id: 21, provider: 'claude-code', model: null, permission_mode: 'unattended' })
})

it.each([false, true])('asks for a new team when the chosen one leaves the list (prefilled: %s)', async (prefilled) => {
  serve({ rows: [] })
  const onSubmit = vi.fn(async () => null)
  const props = { loading: false, busy: false, onSubmit, onClose: () => undefined,
    initial: prefilled ? { preset_id: 11, scope_id: 31, provider: 'claude-code' as const, model: '11-claude-code-worker' } : undefined }
  const actor = userEvent.setup()
  const { rerender } = render(<LaunchDialog teams={TEAMS} {...props} />)
  const dialog = await screen.findByRole('dialog')
  if (!prefilled) await actor.selectOptions(within(dialog).getByLabelText('Team'), 'Docs team')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('31'))
  await within(dialog).findByRole('option', { name: '11-claude-code-worker (Builder, Reviewer)' })
  if (!prefilled) await actor.selectOptions(within(dialog).getByLabelText('Model'), '11-claude-code-worker')
  expect(within(dialog).getByLabelText('Model')).toHaveValue('11-claude-code-worker')

  rerender(<LaunchDialog teams={[TEAMS[0]]} {...props} />)

  expect(within(dialog).getByLabelText('Team')).toHaveValue('')
  expect(within(dialog).getByRole('button', { name: 'Launch' })).toBeDisabled()
  await actor.selectOptions(within(dialog).getByLabelText('Team'), 'Core team')
  await waitFor(() => expect(within(dialog).getByLabelText('Repository')).toHaveValue('21'))
  await screen.findByRole('radiogroup')
  await actor.click(within(dialog).getByRole('button', { name: 'Launch' }))
  expect(onSubmit).toHaveBeenCalledWith({ preset_id: 7, scope_id: 21, provider: 'claude-code', model: null, permission_mode: 'unattended' })
})

it('shows no token, ticket, pane id, process id, checkout path or harness session id', async () => {
  serve({ rows: [session(), session({ id: 9, my_role: 'watch', owner_user_id: 2, preset_id: 11 })], waiting: true })
  show()
  await screen.findByRole('region', { name: 'Supervisors you can watch' })

  const text = document.body.textContent ?? ''
  for (const secret of Object.values(SECRETS)) expect(text).not.toContain(String(secret))
})

it('reads the sessions every 5 seconds while visible, and not while the tab is hidden', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const calls = serve({ rows: [session()] })
  show()
  const reads = () => calls.filter((call) => call.path === 'supervisor-sessions').length
  await waitFor(() => expect(reads()).toBe(1))

  await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
  expect(reads()).toBe(2)
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
  await act(async () => { await vi.advanceTimersByTimeAsync(10000) })
  expect(reads()).toBe(2)
})

it.each([
  [{ can_restart: true }, [{ id: 4, display_name: 'Kai Chen' }], 'Kai Chen, an admin, stopped this Supervisor. Resume it, or start a fresh conversation.'],
  [{ can_restart: false }, [], 'An admin stopped this Supervisor. Its recorded settings can no longer be used; launch again.'],
] as const)('tells the owner which admin stopped it (%o)', async (over, users, sentence) => {
  serve({ rows: [session({ state: 'stopped', stopped_by_admin_id: 4, ...over })] }, (call) => call.path === 'users' ? json(users) : undefined)
  show()
  expect(await screen.findByText(sentence)).toBeInTheDocument()
})
