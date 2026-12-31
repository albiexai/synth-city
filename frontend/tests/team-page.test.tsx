import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentTeamsPage } from '../src/features/agent-teams/AgentTeamsPage'
import { OperatorTokenDialog } from '../src/features/agent-teams/OperatorTokenDialog'
import { PermissionsProvider } from '../src/features/auth/usePermissions'
import { resetAuthState, useSessionGate } from '../src/features/auth/useSession'
import { KillSessionDialog } from '../src/features/cc-bridge/KillSessionDialog'
import { clearUserSession, setUserSession } from '../src/lib/authHeaders'
import { fetchProviderLaunchOptions } from '../src/hooks/useProviders'
import { ProviderProvider, useProviderContext } from '../src/contexts/ProviderContext'
import {
  deleteAgentTeamPreset, deleteAgentTeamSlot, duplicateAgentTeamPreset, fetchAgentTeamPresets, fetchGithubRecoveryGateActive,
  planAgentTeamLaunch, reorderAgentTeamSlots, updateAgentTeamLeader, updateAgentTeamPreset, updateAgentTeamSlot,
} from '../src/features/agent-teams/api'
import { clearOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { resetFactoryReads } from '../src/features/factory/reads'
import type { AgentTeamPreset, AgentTeamSummary } from '../src/types/agentTeams'
import { fixtureFetch, jsonResponse } from './helpers/factory'
import { asAdmin, asDirector, fixtureFetch as signedInFetch } from './helpers/authStatus'

// #542: a team opens as a readable page. Header and members first, editing behind Edit team.
vi.mock('../src/features/agent-teams/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/features/agent-teams/api')>()
  return {
    ...actual,
    fetchAgentTeamPresets: vi.fn(),
    fetchTeamGithubScopes: vi.fn().mockResolvedValue({ scopes: [] }),
    fetchGithubWorkItems: vi.fn().mockResolvedValue({ items: [] }),
    fetchGithubRecoveryGateActive: vi.fn().mockResolvedValue({ active: false }),
    fetchAgentTeamActivity: vi.fn().mockResolvedValue({ preset_id: 1, checked_at: '', valid_until: '2000-01-01T00:00:00Z', slots: [] }),
    updateAgentTeamPreset: vi.fn(),
    updateAgentTeamSlot: vi.fn(),
    duplicateAgentTeamPreset: vi.fn(),
    deleteAgentTeamPreset: vi.fn(),
    deleteAgentTeamSlot: vi.fn(),
    reorderAgentTeamSlots: vi.fn(),
    updateAgentTeamLeader: vi.fn(),
    planAgentTeamLaunch: vi.fn().mockResolvedValue({ preset_id: 1, items: [], plan_hash: 'h', warnings: [] }),
  }
})
vi.mock('../src/features/agent-teams/BacklogCoordination', () => ({ BacklogCoordination: () => null }))
vi.mock('../src/features/agent-teams/HumanActionSummary', () => ({ HumanActionSummary: () => <p>HUMAN-ACTIONS</p> }))
vi.mock('../src/hooks/useProviders', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/hooks/useProviders')>()
  return { ...actual, fetchProviderLaunchOptions: vi.fn(async (provider: string) => ({ provider, supported_launch_modes: ['plain'] })) }
})

const stamp = '2026-10-12T12:00:00Z'
const slot = (id: number, name: string, extra: Record<string, unknown> = {}) => ({
  id, preset_id: 1, position: id, display_name: name, provider: 'claude-code', repo_id: 'repo',
  repo_path: `/work/${name}`, repo_name: 'repo', launch_mode: 'plain', launch_options: { model: 'Sonnet 5.5' }, enabled: true,
  created_at: stamp, updated_at: stamp, role: 'Implements', ...extra,
})
const team = {
  id: 1, name: 'major-release-v3', description: 'Release Deck v3.0.0 and its website.', created_at: stamp, updated_at: stamp,
  autonomy_enabled: false, leader_slot_id: 11,
  slots: [
    slot(11, 'R1 Leader', { role: 'Leader', charter: 'Coordinate the release across repositories.' }),
    slot(12, 'R2 implementer'),
    slot(13, 'R3 implementer', { enabled: false }),
    slot(14, 'R4 verifier', { role: 'Reviews' }),
  ],
} as unknown as AgentTeamPreset

const summary = {
  preset_id: 1, description: 'Release Deck v3.0.0 and its website.', parent_issue_url: 'https://github.com/o/r/issues/490',
  supervisor: 'none', supervisor_observation: { status: 'healthy', actor_id: 1, checked_at: new Date(Date.now() - 120000).toISOString(), next_check_at: new Date(Date.now() + 480000).toISOString(), grace_seconds: 1800, note: null, attention: null },
  checked_at: new Date().toISOString(), valid_until: new Date(Date.now() + 15000).toISOString(), coverage_complete: true, hold_code: null,
  attention: [], human_actions: [], remaining_work: { state: 'known', unfinished_items: 0, reported_items: 0, confidence: 'unknown', reason: 'complete' },
  next_actors: [], next_actor_coverage_complete: true,
  campaign: { backlog_state: 'available', done_count: 2, latest_done: [{ title: 'Notes', merged_at: null }], under_way_count: 1, under_way: [{ title: 'Files', owner_short_name: 'R2', state_phrase: 'building it' }], queued_count: 0, queued: [], not_started_count: 1, not_started_groups: [], decisions_ahead: [] },
} as unknown as AgentTeamSummary

beforeEach(() => {
  resetFactoryReads()
  clearOperatorToken()
  // The person for the team actions is a Director of team 1. A case that needs more says so.
  asDirector([1])
  vi.mocked(fetchAgentTeamPresets).mockResolvedValue({ presets: [team] })
  vi.mocked(updateAgentTeamPreset).mockResolvedValue({ ...team, name: 'renamed' } as AgentTeamPreset)
  vi.mocked(duplicateAgentTeamPreset).mockResolvedValue({ ...team, id: 2, name: 'major-release-v3 copy' } as AgentTeamPreset)
  vi.mocked(deleteAgentTeamPreset).mockResolvedValue(undefined as never)
  vi.mocked(deleteAgentTeamSlot).mockResolvedValue(team)
  vi.mocked(reorderAgentTeamSlots).mockResolvedValue(team)
  vi.mocked(updateAgentTeamLeader).mockResolvedValue(team)
  signedInFetch((path) => {
    if (path === 'agent-teams/presets/1/summary') return jsonResponse(summary)
    if (path === 'agent-teams/presets/1/directors') return jsonResponse({
      created_by_user_id: null,
      directors: [{ user_id: 1, display_name: 'Director', added_at: stamp, added_by_user_id: null }],
    })
    if (path === 'users') return jsonResponse([{ id: 1, github_login: null, display_name: 'Director', is_bootstrap: true }])
    if (path === 'agent-teams/presets/1/github-scopes') return jsonResponse({ scopes: [{ id: 1 }, { id: 2 }] })
    if (path === 'factory/work-items') return jsonResponse({ counts: { total: 2, active: 0, attention: 0, finished: 0, queued: 0, review: 0, unknown: 0 }, items: [], total: 2, has_more: false, next_cursor: null, generated_at: stamp, filters: {}, schema_version: 1 })
    return jsonResponse({ detail: 'x' }, 404)
  })
})
afterEach(() => {
  cleanup()
  clearUserSession()
  clearOperatorToken()
  resetAuthState()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

function SignedInTeam() {
  useSessionGate()
  return <PermissionsProvider><AgentTeamsPage /></PermissionsProvider>
}

function open(path = '/teams/1?tab=roster') {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes><Route path="/teams/:teamId" element={<SignedInTeam />} /></Routes>
    </MemoryRouter>,
  )
}

/** Says when the install is known: before that no dialog shows a warning. */
function InstallRead() {
  return useProviderContext().installationSearch ? <p>install read</p> : null
}

describe('shared OS user warning', () => { // invariant
  it.each(['shared', 'separate', 'unknown'] as const)('uses existing evidence on Teams and in the key prompt (%s)', async (mode) => {
    const installationSearch = mode === 'unknown' ? undefined : {
      controller_user: 'controller', agent_user: mode === 'shared' ? null : 'agent', path: '',
    }
    const { requests } = fixtureFetch((path) => path === 'providers'
      ? jsonResponse({ providers: [], count: 0, installation_search: installationSearch })
      : jsonResponse({ detail: 'not needed by this test' }, 404))
    const warning = /agents running as the controller can read the Director key/i
    const unknown = /could not verify whether the controller and agents share an OS user/i
    const view = (dialogOpen: boolean) => (
      <MemoryRouter initialEntries={['/teams/1?tab=roster']}>
        <ProviderProvider>
          <Routes><Route path="/teams/:teamId" element={<AgentTeamsPage />} /></Routes>
          <OperatorTokenDialog open={dialogOpen} value="" error={null} onValueChange={vi.fn()} onSubmit={vi.fn()} onCancel={vi.fn()} />
        </ProviderProvider>
      </MemoryRouter>
    )
    const { rerender } = render(view(false))
    await waitFor(() => expect(requests.filter(({ path }) => path === 'providers')).toHaveLength(1))
    if (mode === 'shared') expect(await screen.findByText(warning)).toBeVisible()
    else expect(screen.queryByText(warning)).not.toBeInTheDocument()
    if (mode === 'unknown') expect(await screen.findByText(unknown)).toBeVisible()
    else expect(screen.queryByText(unknown)).not.toBeInTheDocument()

    rerender(view(true))
    const dialog = screen.getByRole('dialog', { name: 'Director key' })
    if (mode === 'shared') expect(await within(dialog).findByText(warning)).toBeVisible()
    else expect(within(dialog).queryByText(warning)).not.toBeInTheDocument()
    if (mode === 'unknown') expect(within(dialog).getByText(unknown)).toBeVisible()
    else expect(within(dialog).queryByText(unknown)).not.toBeInTheDocument()
    expect(requests.filter(({ path }) => path === 'providers')).toHaveLength(1)
    expect(requests.some(({ path }) => path === 'harness-scope')).toBe(false)
  })

  it.each(['shared', 'separate'] as const)('follows the install in the Kill dialog, which asks for the key when none is held (%s)', async (mode) => {
    clearUserSession()
    const installationSearch = { controller_user: 'controller', agent_user: mode === 'shared' ? null : 'agent', path: '' }
    fixtureFetch((path) => path === 'providers'
      ? jsonResponse({ providers: [], count: 0, installation_search: installationSearch })
      : jsonResponse({ detail: 'not needed by this test' }, 404))
    render(
      <MemoryRouter>
        <ProviderProvider>
          <InstallRead />
          <KillSessionDialog open onOpenChange={vi.fn()} session={{ session_name: 'deck:1' } as never} isWorktreeSession={false} onKilled={vi.fn()} />
        </ProviderProvider>
      </MemoryRouter>,
    )
    expect(await screen.findByText('install read')).toBeInTheDocument()
    const dialog = screen.getByRole('dialog', { name: /^Kill deck:1/ })
    expect(within(dialog).getByLabelText('Director key')).toBeVisible()
    const warning = within(dialog).queryByText(/agents running as the controller can read the Director key/i)
    if (mode === 'shared') expect(warning).toBeVisible()
    else expect(warning).not.toBeInTheDocument()
    expect(within(dialog).queryByText(/could not verify whether/i)).not.toBeInTheDocument()
  })
})

describe('Teams action permissions', () => {
  function signIn(role: 'member' | 'admin' = 'member', alreadyDirects = false) {
    let directed = alreadyDirects
    clearOperatorToken()
    setUserSession('fixture-session')
    resetAuthState()
    const directors = [{ user_id: 1, display_name: 'Director', added_at: stamp, added_by_user_id: null }]
    fixtureFetch((path, _query, init) => {
      if (path === 'auth/status') return jsonResponse({ signin_enabled: true, device_flow_enabled: false })
      if (path === 'auth/me') return jsonResponse({
        user_id: 2, github_login: 'actor', display_name: 'Actor', github_avatar_url: null,
        role, credential: 'session', directed_preset_ids: directed ? [1] : [],
      })
      if (path === 'users') return jsonResponse([{ id: 2, display_name: 'Actor', github_login: 'actor', role }])
      if (path === 'agent-teams/presets/1/directors') {
        if (init?.method !== 'POST') return jsonResponse({ created_by_user_id: null, directors })
        const headers = new Headers(init.headers)
        expect(headers.get('x-synth-city-user-session')).toBe('fixture-session')
        expect(headers.has('x-synth-city-operator-token')).toBe(false)
        expect(JSON.parse(String(init.body))).toEqual({ user_id: 2 })
        directed = true
        const director = { user_id: 2, display_name: 'Actor', added_at: stamp, added_by_user_id: 2 }
        directors.push(director)
        return jsonResponse(director, 201)
      }
      return jsonResponse({ detail: 'fixture' }, 404)
    })
    open()
  }

  it('test_disabled_action_has_reason_notice', async () => {
    signIn()
    const header = await screen.findByRole('banner', { name: /Team:/ })
    const edit = within(header).getByRole('button', { name: 'Edit team' })
    await waitFor(() => expect(edit).toHaveAttribute('aria-disabled', 'true'))
    expect(edit).toHaveAccessibleDescription('You are not a Director of this team.')
    expect(within(header).getByText('You are not a Director of this team.')).toBeVisible()
    expect(within(header).getByRole('button', { name: 'Duplicate team' })).toBeEnabled()
    expect(within(header).queryByRole('link', { name: 'Add yourself as a Director' })).not.toBeInTheDocument()
    expect(fetchProviderLaunchOptions).not.toHaveBeenCalled()
  })

  it.each([
    ['failed', () => jsonResponse({ detail: 'fixture unavailable' }, 503)],
    ['malformed', () => jsonResponse({ signin_enabled: 'unknown' })],
  ])('keeps launch options available after a %s auth-status response', async (_name, statusReply) => {
    fixtureFetch((path) => path === 'auth/status' ? statusReply() : jsonResponse({ detail: 'fixture' }, 404))
    open()
    await waitFor(() => expect(fetchProviderLaunchOptions).toHaveBeenCalled())
  })

  it.each([
    ['fails', () => jsonResponse({ detail: 'fixture unavailable' }, 503)],
    ['is malformed', () => jsonResponse({ role: 'member', directed_preset_ids: 'unknown' })],
  ])('reads Teams launch options when the completed session identity %s', async (_name, identityReply) => {
    clearOperatorToken()
    setUserSession('fixture-session')
    resetAuthState()
    let finishIdentity!: (answer: Response) => void
    const pendingIdentity = new Promise<Response>((resolve) => { finishIdentity = resolve })
    fixtureFetch((path) => {
      if (path === 'auth/status') return jsonResponse({ signin_enabled: true, device_flow_enabled: false })
      if (path === 'auth/me') return pendingIdentity
      return jsonResponse({ detail: 'fixture' }, 404)
    })
    open()
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/auth/me'))).toBe(true))
    expect(fetchProviderLaunchOptions).not.toHaveBeenCalled()
    finishIdentity(identityReply())
    await waitFor(() => expect(fetchProviderLaunchOptions).toHaveBeenCalled())
  })

  it('lets a member Director edit this team but describes and blocks team deletion', async () => {
    const user = userEvent.setup()
    signIn('member', true)
    const edit = await screen.findByRole('button', { name: 'Edit team' })
    await user.click(edit)
    const panel = await screen.findByRole('region', { name: 'Edit team' })
    const remove = within(panel).getByRole('button', { name: 'Delete', exact: true })
    await waitFor(() => expect(remove).toHaveAttribute('aria-disabled', 'true'))
    expect(remove).toHaveAccessibleDescription('Only an admin can do this.')
    await user.click(remove)
    expect(deleteAgentTeamPreset).not.toHaveBeenCalled()
    expect(within(panel).getByRole('button', { name: 'Save' })).toBeEnabled()
  })

  // #2284: a member Director reads no launch options, so the dialog has no list of modes to check the slot's mode against.
  it('keeps the slot launch mode when a member Director saves it with no launch options loaded', async () => {
    const user = userEvent.setup()
    vi.mocked(fetchAgentTeamPresets).mockResolvedValue({ presets: [{ ...team, slots: [slot(12, 'R2 implementer', { launch_mode: 'resume' })] } as unknown as AgentTeamPreset] })
    vi.mocked(updateAgentTeamSlot).mockResolvedValue(team)
    signIn('member', true)
    await user.click(await screen.findByRole('button', { name: 'Actions for R2 implementer' }))
    await user.click(screen.getByRole('menuitem', { name: 'Edit' }))
    const dialog = await screen.findByRole('dialog', { name: 'Edit Slot' })
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(updateAgentTeamSlot).toHaveBeenCalled())
    expect(vi.mocked(updateAgentTeamSlot).mock.calls[0][1]).toMatchObject({ launch_mode: 'resume' })
    expect(fetchProviderLaunchOptions).not.toHaveBeenCalled()
  })

  it('shares the roster notice and blocks member and autonomy actions for a viewer', async () => {
    const user = userEvent.setup()
    signIn()
    const add = await screen.findByRole('button', { name: 'Add member' })
    await waitFor(() => expect(add).toHaveAttribute('aria-disabled', 'true'))
    const why = 'You are not a Director of this team.'
    expect(add).toHaveAccessibleDescription(why)
    await user.click(add)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Actions for R2 implementer' }))
    const menu = screen.getByRole('menu', { name: 'Actions for R2 implementer' })
    for (const control of within(menu).getAllByRole('menuitem')) {
      expect(control).toHaveAccessibleDescription(why)
      await user.click(control)
      expect(menu).toBeVisible()
    }
    expect(planAgentTeamLaunch).not.toHaveBeenCalled()
    expect(deleteAgentTeamSlot).not.toHaveBeenCalled()
    expect(reorderAgentTeamSlots).not.toHaveBeenCalled()
    expect(updateAgentTeamLeader).not.toHaveBeenCalled()
    await user.click(screen.getByRole('tab', { name: 'Autonomy' }))
    const toggle = await screen.findByRole('switch', { name: 'Enable autonomous GitHub dispatch' })
    const pause = screen.getByRole('button', { name: 'Pause new dispatch' })
    const repository = screen.getByRole('button', { name: 'Add a repository' })
    const gateCheckCount = vi.mocked(fetchGithubRecoveryGateActive).mock.calls.length
    for (const control of [toggle, pause, repository]) {
      expect(control).toHaveAccessibleDescription(why)
      await user.click(control)
    }
    expect(fetchGithubRecoveryGateActive).toHaveBeenCalledTimes(gateCheckCount)
    expect(screen.queryByLabelText('Reason', { exact: true })).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(updateAgentTeamPreset).not.toHaveBeenCalled()
  })

  it('test_admin_add_self_enables_actions', async () => {
    const user = userEvent.setup()
    signIn('admin')
    const edit = await screen.findByRole('button', { name: 'Edit team' })
    await waitFor(() => expect(edit).toHaveAttribute('aria-disabled', 'true'))
    const header = screen.getByRole('banner', { name: /Team:/ })
    const addSelfLink = within(header).getByRole('link', { name: 'Add yourself as a Director' })
    expect(addSelfLink).toHaveAttribute('href', '/teams/1#directors')
    await user.click(addSelfLink)
    const directors = screen.getByRole('region', { name: 'Directors' })
    await user.click(await within(directors).findByRole('button', { name: 'Add yourself as a Director' }))
    expect(fetchProviderLaunchOptions).toHaveBeenCalled()
    const currentEdit = screen.getByRole('button', { name: 'Edit team' })
    await waitFor(() => expect(currentEdit).not.toHaveAttribute('aria-disabled'))
    await user.click(currentEdit)
    expect(await screen.findByRole('region', { name: 'Edit team' })).toBeVisible()
  })

  it('test_aria_disabled_action_does_nothing', async () => {
    const user = userEvent.setup()
    signIn()
    const edit = await screen.findByRole('button', { name: 'Edit team' })
    await screen.findByText('You are not a Director of this team.', { selector: 'header p' })
    await user.click(edit)
    edit.focus()
    await user.keyboard('{Enter} ')
    fireEvent.click(edit)
    expect(screen.queryByRole('region', { name: 'Edit team' })).not.toBeInTheDocument()
    expect(updateAgentTeamPreset).not.toHaveBeenCalled()
  })
})

describe('header', () => { // invariant
  it('shows the name, state, Leader, supervisor and work first, has no counter tiles, orders Progress below the members, and keeps the team status behind a closed disclosure', async () => {
    {
      open()
      const header = await screen.findByRole('banner', { name: 'Team: major-release-v3' })
      expect(within(header).getByRole('heading', { level: 2, name: 'major-release-v3' })).toBeInTheDocument()
      expect(within(header).getByText('Paused')).toBeInTheDocument()
      expect(within(header).getByText('Release Deck v3.0.0 and its website.')).toBeInTheDocument()
      expect(within(header).getByText('R1 Leader')).toBeInTheDocument()
      await within(header).findByText('Healthy')
      expect(within(header).getByRole('link', { name: 'Manage ›' })).toHaveAttribute('href', '/repositories')
      await waitFor(() => expect(within(header).getByText(/2 items, 0 active/)).toBeInTheDocument())
      expect(within(header).getByRole('link', { name: 'View in Work ›' })).toHaveAttribute('href', '/work?team_id=1')
      expect(within(header).getByRole('button', { name: 'Plan launch' })).toBeEnabled()
      expect(within(header).getByRole('button', { name: 'Turn on autonomy' })).toBeInTheDocument()
    }
    {
      await screen.findByRole('banner', { name: /Team:/ })
      expect(screen.getByText('Teams of agents that work on your repositories.')).toBeInTheDocument()
      for (const word of ['Slots', 'Enabled']) expect(screen.queryByText(word, { exact: true })).not.toBeInTheDocument()
    }
    {
      const header = await screen.findByRole('banner', { name: /Team:/ })
      const members = screen.getByRole('heading', { name: /^Members/ })
      const progress = await screen.findByRole('heading', { name: /^Progress/ })
      const status = screen.getByText('Team status')
      const before = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
      expect(before(header, members)).toBe(true)
      expect(before(members, progress)).toBe(true)
      expect(before(progress, status)).toBe(true)
      expect(screen.getByRole('img', { name: /2 done, 1 under way, 1 still to do, backlog known/ })).toBeInTheDocument()
    }
    {
      const status = (await screen.findByText('Team status')).closest('details')!
      expect(status).not.toHaveAttribute('open')
      expect(within(status).getByRole('region', { name: 'Team summary' }).closest('details')).toBe(status)
    }
  })

  it('opens the Autonomy tab at the existing switch, and moves no switch into the header', async () => {
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Turn on autonomy' }))
    expect(screen.getByRole('tab', { name: 'Autonomy' })).toHaveAttribute('data-state', 'active')
    const toggle = await screen.findByRole('switch', { name: 'Enable autonomous GitHub dispatch' })
    await waitFor(() => expect(toggle).toHaveFocus())
    expect(screen.getAllByRole('switch')).toHaveLength(1)
  })
})

describe('Edit team', () => { // invariant
  it('shows no editable team field until Edit team is selected, and opens in the page, not in a dialog', async () => {
    {
      const user = userEvent.setup()
      open()
      await screen.findByRole('banner', { name: /Team:/ })
      expect(screen.queryByLabelText('Name')).not.toBeInTheDocument()
      expect(screen.queryByLabelText('Description')).not.toBeInTheDocument()
      for (const name of ['Save', 'Duplicate']) expect(screen.queryByRole('button', { name })).not.toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: 'Edit team' }))
      const dialog = within(await screen.findByRole('region', { name: 'Edit team' }))
      expect(dialog.getByLabelText('Name')).toHaveValue('major-release-v3')
      expect(dialog.getByLabelText('Description')).toHaveValue('Release Deck v3.0.0 and its website.')
      for (const name of ['Save', 'Duplicate', 'Delete']) expect(dialog.getByRole('button', { name })).toBeInTheDocument()
    }
    cleanup()

    {
      const user = userEvent.setup()
      open()
      await user.click(await screen.findByRole('button', { name: 'Edit team' }))
      const panel = await screen.findByRole('region', { name: 'Edit team' })
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      expect(within(panel).getByLabelText('Name')).toHaveFocus()
      await user.keyboard('{Escape}')
      expect(screen.queryByRole('region', { name: 'Edit team' })).not.toBeInTheDocument()
    }
  })

  it('saves with the same request as before and closes', async () => {
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Edit team' }))
    const dialog = within(await screen.findByRole('region', { name: 'Edit team' }))
    await user.clear(dialog.getByLabelText('Name'))
    await user.type(dialog.getByLabelText('Name'), 'renamed')
    await user.click(dialog.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(updateAgentTeamPreset).toHaveBeenCalledWith(1, { name: 'renamed', description: 'Release Deck v3.0.0 and its website.' }, { kind: 'session', token: 'test-session' }))
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Edit team' })).not.toBeInTheDocument())
  })

  it('keeps the dialog and the text when a save fails', async () => {
    vi.mocked(updateAgentTeamPreset).mockRejectedValue(new Error('refused'))
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Edit team' }))
    const dialog = within(await screen.findByRole('region', { name: 'Edit team' }))
    await user.type(dialog.getByLabelText('Name'), ' x')
    await user.click(dialog.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(updateAgentTeamPreset).toHaveBeenCalled())
    expect(screen.getByRole('region', { name: 'Edit team' })).toBeInTheDocument()
    expect(dialog.getByLabelText('Name')).toHaveValue('major-release-v3 x')
  })

  it('duplicates and deletes through the existing handlers', async () => {
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Edit team' }))
    await user.click(within(await screen.findByRole('region', { name: 'Edit team' })).getByRole('button', { name: 'Duplicate' }))
    await waitFor(() => expect(duplicateAgentTeamPreset).toHaveBeenCalledWith(1, { name: 'major-release-v3 copy' }, { kind: 'session', token: 'test-session' }))
  })

  it('deletes through the existing handler', async () => {
    asAdmin() // only an admin deletes a team
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Edit team' }))
    await user.click(within(await screen.findByRole('region', { name: 'Edit team' })).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(deleteAgentTeamPreset).toHaveBeenCalledWith(1, { kind: 'session', token: 'test-session' }))
  })
})

describe('members', () => { // invariant
  it('lists every member as a compact row with no charter or folder, and shows them when a row is expanded', async () => {
    {
      open()
      const rows = await screen.findAllByRole('listitem')
      const members = rows.filter((row) => within(row).queryByRole('button', { name: /^Details for / }))
      expect(members).toHaveLength(4)
      expect(screen.getByRole('heading', { name: /^Members/ })).toHaveTextContent('4')
      expect(screen.queryByText('Coordinate the release across repositories.')).not.toBeInTheDocument()
      expect(screen.queryByText('/work/R1 Leader')).not.toBeInTheDocument()
      const leader = members[0]
      expect(leader).toHaveTextContent('R1 Leader')
      expect(leader).toHaveTextContent('Leader')
      expect(leader).toHaveTextContent('Claude Code · Sonnet 5.5')
      expect(members[2]).toHaveTextContent('Disabled')
    }
    {
      const user = userEvent.setup()
      await user.click(await screen.findByRole('button', { name: 'Details for R1 Leader' }))
      expect(screen.getByText('Coordinate the release across repositories.')).toBeInTheDocument()
      expect(screen.getByText('/work/R1 Leader')).toBeInTheDocument()
      expect(screen.getByText('ASD-STE100')).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: 'Details for R1 Leader' }))
      expect(screen.queryByText('Coordinate the release across repositories.')).not.toBeInTheDocument()
    }
  })

  it('puts the actions in the row menu', async () => {
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Actions for R2 implementer' }))
    const menu = within(screen.getByRole('menu', { name: 'Actions for R2 implementer' }))
    expect(menu.getAllByRole('menuitem').map((item) => item.textContent)).toEqual(['Launch', 'Edit', 'Set Leader', 'Move up', 'Move down', 'Delete'])
    // The Leader row has no Set Leader, and the first row cannot move up.
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('button', { name: 'Actions for R1 Leader' }))
    const leaderMenu = within(screen.getByRole('menu', { name: 'Actions for R1 Leader' }))
    expect(leaderMenu.queryByRole('menuitem', { name: 'Set Leader' })).not.toBeInTheDocument()
    expect(leaderMenu.getByRole('menuitem', { name: 'Move up' })).toBeDisabled()
  })

  it('runs Set Leader, Move and Launch through the existing handlers', async () => {
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Actions for R2 implementer' }))
    await user.click(screen.getByRole('menuitem', { name: 'Set Leader' }))
    await waitFor(() => expect(updateAgentTeamLeader).toHaveBeenCalledWith(1, expect.objectContaining({ leader_slot_id: 12 }), { kind: 'session', token: 'test-session' }))
    await user.click(screen.getByRole('button', { name: 'Actions for R2 implementer' }))
    await user.click(screen.getByRole('menuitem', { name: 'Move down' }))
    await waitFor(() => expect(reorderAgentTeamSlots).toHaveBeenCalledWith(1, [11, 13, 12, 14], { kind: 'session', token: 'test-session' }))
    await user.click(screen.getByRole('button', { name: 'Actions for R2 implementer' }))
    await user.click(screen.getByRole('menuitem', { name: 'Launch' }))
    await waitFor(() => expect(planAgentTeamLaunch).toHaveBeenCalledWith(1, expect.objectContaining({ slot_ids: [12] }), { kind: 'session', token: 'test-session' }))
  })

  it('runs Delete through the existing handler', async () => {
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Actions for R4 verifier' }))
    await user.click(screen.getByRole('menuitem', { name: 'Delete' }))
    await waitFor(() => expect(deleteAgentTeamSlot).toHaveBeenCalledWith(14, { kind: 'session', token: 'test-session' }))
  })

  it('cannot launch a disabled member', async () => {
    const user = userEvent.setup()
    open()
    await user.click(await screen.findByRole('button', { name: 'Actions for R3 implementer' }))
    expect(screen.getByRole('menuitem', { name: 'Launch' })).toBeDisabled()
  })

  it('opens the slot form from Add member and the role edit form with the saved capability tier', async () => {
    {
      const user = userEvent.setup()
      open()
      await user.click(await screen.findByRole('button', { name: 'Add member' }))
      expect(await screen.findByRole('dialog')).toBeInTheDocument()
      expect(screen.getByRole('combobox', { name: 'Capability tier' })).toHaveTextContent('Default (high)')
      expect(screen.getByRole('textbox', { name: 'Role' })).toHaveAccessibleDescription(
        /By default, the Verifier role makes a member eligible to record a review verdict/)
    }
    cleanup()

    {
      const user = userEvent.setup()
      vi.mocked(fetchAgentTeamPresets).mockResolvedValue({
        presets: [{ ...team, slots: team.slots.map((member) => member.id === 12
          ? { ...member, capability_tier: 'medium' } : member) }],
      })
      open()
      await user.click(await screen.findByRole('button', { name: 'Actions for R2 implementer' }))
      await user.click(screen.getByRole('menuitem', { name: 'Edit' }))
      expect(await screen.findByRole('combobox', { name: 'Capability tier' })).toHaveTextContent('Medium')
    }
  })
})

// #869: the slot row and the launch plan show the Claude model and effort.
describe('Claude model and effort', () => { // invariant
  const ARN = 'arn:aws:bedrock:us-east-1:123456789012:inference-profile/profile-1'
  const claudeTeam = {
    ...team,
    slots: [
      slot(11, 'R1 Leader', { role: 'Leader', launch_options: { model: 'claude-opus-5-5', reasoning_effort: 'high' } }),
      slot(12, 'R2 implementer', { launch_options: {} }),
      slot(13, 'R3 implementer', { launch_options: { reasoning_effort: 'low' } }),
      slot(14, 'R4 verifier', { launch_options: { platform: 'bedrock', bedrock_model: ARN } }),
    ],
  } as unknown as AgentTeamPreset

  function memberRows() {
    return screen.getAllByRole('listitem').filter((row) => within(row).queryByRole('button', { name: /^Details for / }))
  }

  it('shows the model and the effort on the member row and on each launch plan row', async () => {
    {
      vi.mocked(fetchAgentTeamPresets).mockResolvedValue({ presets: [claudeTeam] })
      open()
      await screen.findAllByRole('listitem')
      const rows = memberRows()
      expect(rows[0]).toHaveTextContent('Claude Code · claude-opus-5-5 · high effort')
      expect(rows[1]).toHaveTextContent('Claude Code')
      expect(rows[1]).not.toHaveTextContent('effort')
      expect(rows[1]).not.toHaveTextContent('Claude Code ·')
      expect(rows[2]).toHaveTextContent('Claude Code · low effort')
      expect(rows[3]).toHaveTextContent(`Claude Code · ${ARN}`)
    }
    cleanup()

    {
      const user = userEvent.setup()
      const item = (slotId: number, name: string, extra: Record<string, unknown>) => ({
        slot_id: slotId, slot_name: name, provider: 'claude-code', repo_id: 'repo', repo_path: `/work/${name}`, repo_name: 'repo',
        action: 'spawn', status: 'ready', reasons: [], ...extra,
      })
      vi.mocked(planAgentTeamLaunch).mockResolvedValueOnce({
        preset_id: 1, plan_hash: 'h', generated_at: stamp, can_launch: true, reuse_count: 0, adopt_count: 0, spawn_count: 3,
        skipped_count: 0, blocked_count: 0, warnings: [], host_warning: 'The host is low on memory. New work waits.',
        items: [
          item(11, 'Opus builder', { model: 'claude-opus-5-5', reasoning_effort: 'xhigh' }),
          item(12, 'Default builder', {}),
          item(14, 'Bedrock builder', { model: ARN, reasoning_effort: null }),
        ],
      } as never)
      vi.mocked(fetchAgentTeamPresets).mockResolvedValue({ presets: [claudeTeam] })
      open()
      await user.click(await screen.findByRole('button', { name: 'Actions for R2 implementer' }))
      await user.click(screen.getByRole('menuitem', { name: 'Launch' }))

      expect(await screen.findByText('Model: claude-opus-5-5 · xhigh effort')).toBeInTheDocument()
      expect(screen.getByText(`Model: ${ARN}`)).toBeInTheDocument()
      expect(within(screen.getByRole('dialog')).getByRole('status')).toHaveTextContent('New work waits.')
      expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Launch' })).toBeEnabled()
      const defaultRow = screen.getByText('Default builder').closest('div.rounded-lg') as HTMLElement
      expect(within(defaultRow).queryByText(/^Model:/)).not.toBeInTheDocument()
    }
  })
})

// #1833: the page never shows the empty roster as the result of a load or of a failure. A read that has not answered shows
// "Loading…". A failed read shows its message with Retry, and keeps a roster that was shown before. Only a read that answered
// with no teams says "No teams saved."
describe('the saved teams while they load and when the read fails', () => { // invariant
  const EMPTY_TEXT = /No teams saved\.|Select or create a team\.|This team does not exist/
  type Scenario = [name: string, run: (user: ReturnType<typeof userEvent.setup>) => Promise<void>]
  it.each<Scenario>([
    ['while the first read has not answered', async () => {
      vi.mocked(fetchAgentTeamPresets).mockReturnValue(new Promise(() => {}))
      open('/teams/1')
      expect(await screen.findByText('Loading teams…')).toBeInTheDocument()
      expect(screen.getByText('Loading the team…')).toBeInTheDocument()
      expect(screen.queryByText(EMPTY_TEXT)).not.toBeInTheDocument()
    }],
    ['after a failed first read, with Retry that loads the roster', async (user) => {
      vi.mocked(fetchAgentTeamPresets).mockRejectedValueOnce(new Error('Teams unavailable'))
      open('/teams/1')
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('Teams unavailable')
      expect(screen.queryByText(EMPTY_TEXT)).not.toBeInTheDocument()
      await user.click(within(alert).getByRole('button', { name: 'Retry' }))
      expect(await screen.findByRole('heading', { name: 'major-release-v3' })).toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    }],
    ['after a failure whose message is blank, the alert has a fallback text and Retry', async (user) => {
      vi.mocked(fetchAgentTeamPresets).mockRejectedValueOnce(new Error(''))
      open('/teams/1')
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('Failed to load teams')
      expect(screen.queryByText('Loading the team…')).not.toBeInTheDocument()
      await user.click(within(alert).getByRole('button', { name: 'Retry' }))
      expect(await screen.findByRole('heading', { name: 'major-release-v3' })).toBeInTheDocument()
    }],
    ['after a failed refresh, the roster stays and the alert says it may be old', async (user) => {
      open('/teams/1')
      await screen.findByRole('heading', { name: 'major-release-v3' })
      vi.mocked(fetchAgentTeamPresets).mockRejectedValueOnce(new Error('Teams unavailable'))
      await user.click(screen.getByRole('button', { name: 'Refresh' }))
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('Teams unavailable')
      expect(alert).toHaveTextContent('may be out of date')
      expect(screen.getByRole('heading', { name: 'major-release-v3' })).toBeInTheDocument()
    }],
    ['after a read that answered with no teams', async () => {
      vi.mocked(fetchAgentTeamPresets).mockResolvedValue({ presets: [] })
      open('/teams/1')
      expect(await screen.findByText('No teams saved.')).toBeInTheDocument()
      expect(screen.getByText(/This team does not exist/)).toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.queryByText(/^Loading/)).not.toBeInTheDocument()
    }],
  ])('%s', async (_name, run) => {
    await run(userEvent.setup())
  })
})
