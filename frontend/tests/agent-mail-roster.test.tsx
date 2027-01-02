import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { PropsWithChildren } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { TeamTab } from '@/features/agent-mail/TeamTab'
import { OTHER_SESSIONS_LABEL, groupRoster, harnessLabel } from '@/features/agent-mail/roster'
import { setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { PermissionsProvider } from '@/features/auth/usePermissions'
import { refreshAuth, resetAuthState } from '@/features/auth/useSession'
import { setUserSession } from '@/lib/authHeaders'
import type { AgentStatus } from '@/types/agentStatus'
import type { MailMemberResponse, MailSessionResponse } from '@/types/agentMail'
import { fixtureFetch, jsonResponse } from './helpers/factory'

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

const NOW = Date.now()

function agentStatus(overrides: Partial<AgentStatus> = {}): AgentStatus {
  return {
    session_state: 'online', activity_state: 'working', activity_reason: 'native_turn_started',
    wake_state: 'can_wake', wake_reason: null, idle_since: null,
    checked_at: new Date(NOW).toISOString(), valid_until: new Date(NOW + 60_000).toISOString(), ...overrides,
  }
}

function session(id: number, overrides: Partial<MailSessionResponse> = {}): MailSessionResponse {
  return {
    id, provider: 'claude-code', source: 'mcp', session_key: `key-${id}`, cwd: `/work/repo-${id}`,
    mailbox_status: 'connected', last_seen_at: '2026-10-13T08:20:00Z', ...overrides,
  } as MailSessionResponse
}

function member(id: number, name: string, team: string | null, overrides: Partial<MailMemberResponse> = {}): MailMemberResponse {
  return {
    id, identity_key: `slot:${id}`, repo_id: 'r', repo_path: `/work/repo-${id}`, repo_name: 'repo', display_name: name,
    participant_kind: team ? 'team_slot' : 'repo', team_preset_name: team, role: 'implementer',
    charter: `Charter of ${name}: a long instruction text.`, status: 'connected', unread_count: 0, pending_count: 0,
    unseen_pending_count: 0, stale_pending_count: 0, can_nudge: false, wake_methods: ['tmux'], wake_state: 'wakeable',
    last_inbox_checked_at: '2026-10-13T08:20:00Z', sessions: [session(id)], agent_status: agentStatus(), ...overrides,
  } as MailMemberResponse
}

const MEMBERS = [
  member(1, 'R1 Leader', 'major-release-v3'),
  member(2, 'R2 release implementer', 'major-release-v3', { agent_status: agentStatus({ activity_state: 'idle' }) }),
  member(3, 'B2 Product Backend', 'product-reposition-fork', {
    pending_count: 4, unread_count: 2, sessions: [session(3, { provider: 'codex-cli' })],
    agent_status: agentStatus({ session_state: 'offline', wake_state: 'cannot_wake', wake_reason: 'wake_target_unbound' }),
  }),
  member(4, 'claude-deck', null, { participant_kind: 'repo', role: null, charter: null, sessions: [session(4, { provider: 'codex-cli' })] }),
  member(5, 'galactus-ubuntu-upgrade', null, { participant_kind: 'repo', role: null, charter: null, sessions: [] }),
]

function renderTab(members = MEMBERS, handlers: Partial<Record<string, unknown>> = {}, wrapper?: typeof RosterPermissions) {
  const props = {
    onEdit: vi.fn(), onCompose: vi.fn(), onQueueInboxCheck: vi.fn(), onRepoSearchChange: vi.fn(), onStatusFilterChange: vi.fn(),
    ...handlers,
  }
  render(<TeamTab members={members} loading={false} repoSearch="" statusFilter="all" {...(props as object)} />, { wrapper })
  return props as { onEdit: ReturnType<typeof vi.fn>; onCompose: ReturnType<typeof vi.fn>; onQueueInboxCheck: ReturnType<typeof vi.fn> }
}

function RosterPermissions({ children }: PropsWithChildren) {
  return <MemoryRouter><PermissionsProvider>{children}</PermissionsProvider></MemoryRouter>
}

afterEach(() => {
  cleanup()
  sessionStorage.clear()
  resetAuthState()
  vi.unstubAllGlobals()
})

describe('groupRoster', () => { // invariant
  it('groups by team name, then one group for members with no team, and names the harness in plain words', () => {
    const groups = groupRoster(MEMBERS)
    expect(groups.map((group) => [group.label, group.members.length])).toEqual([
      ['major-release-v3', 2], ['product-reposition-fork', 1], [OTHER_SESSIONS_LABEL, 2],
    ])
    expect(groups.map((group) => group.isOther)).toEqual([false, false, true])
    expect(harnessLabel(MEMBERS[0])).toBe('Claude Code')
    expect(harnessLabel(MEMBERS[2])).toBe('Codex')
    expect(harnessLabel(MEMBERS[4])).toBe('No session')
    expect(harnessLabel(member(9, 'x', null, { sessions: [session(9, { provider: 'future-cli' })] }))).toBe('Other harness')
  })
})

describe('Team tab roster', () => {
  it('shows one compact row for each member, hides charter and path until expanded, and collapses members with no team', () => {
    renderTab()
    const first = screen.getByRole('region', { name: 'major-release-v3' })
    expect(within(first).getAllByTestId('roster-row')).toHaveLength(2)
    expect(within(first).getByText('R1 Leader')).toBeInTheDocument()
    expect(within(first).getAllByText('Claude Code')).toHaveLength(2)
    expect(within(first).getByText('Idle')).toBeInTheDocument()
    const second = screen.getByRole('region', { name: 'product-reposition-fork' })
    const row = within(second).getByTestId('roster-row')
    expect(within(row).getByText('Offline')).toBeInTheDocument()
    expect(within(row).getByText('Cannot be woken')).toBeInTheDocument()
    expect(within(row).getByText('Codex')).toBeInTheDocument()
    expect(within(row).getByText(/4 not acknowledged/)).toBeInTheDocument()
    expect(within(row).getByText('2 unread')).toBeInTheDocument()

    expect(screen.queryByText(/Charter of R1 Leader/)).not.toBeInTheDocument()
    expect(screen.queryAllByText('/work/repo-1')).toHaveLength(0)
    const toggle = screen.getByRole('button', { name: 'Show details of R1 Leader' })
    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText(/Charter of R1 Leader/)).toBeInTheDocument()
    expect(screen.getByText('Sessions (1)')).toBeInTheDocument()
    fireEvent.click(toggle)
    expect(screen.queryByText(/Charter of R1 Leader/)).not.toBeInTheDocument()

    expect(screen.getByText(`${OTHER_SESSIONS_LABEL} · 2`)).toBeInTheDocument()
    expect(screen.queryByText('claude-deck')).not.toBeInTheDocument()
    const group = screen.getByRole('region', { name: OTHER_SESSIONS_LABEL })
    fireEvent.click(within(group).getByRole('button', { name: /Show/ }))
    expect(within(group).getByText('claude-deck')).toBeInTheDocument()
    expect(within(group).getByText('galactus-ubuntu-upgrade')).toBeInTheDocument()
  })

  it('names the OpenCode version requirement when an OpenCode member cannot be woken', () => {
    const opencode = member(6, 'O1 OpenCode member', 'opencode-team', {
      sessions: [session(6, { provider: 'opencode-cli' })],
      agent_status: agentStatus({ wake_state: 'cannot_wake', wake_reason: 'opencode_version_unsupported' }),
    })
    renderTab([opencode])
    fireEvent.click(screen.getByRole('button', { name: 'Show details of O1 OpenCode member' }))
    expect(screen.getByText(/OpenCode 2 or later is required/)).toBeInTheDocument()
    expect(screen.queryByText('Albiex Synth City cannot confirm a wake path.')).not.toBeInTheDocument()
  })

  it('runs a row action from the menu, and closes it with Escape while the arrow keys move focus', async () => {
    const handlers = renderTab()
    const trigger = screen.getByRole('button', { name: 'Actions for R1 Leader' })
    fireEvent.click(trigger)
    const menu = screen.getByRole('menu', { name: 'Actions for R1 Leader' })
    const items = within(menu).getAllByRole('menuitem')
    expect(items.map((item) => item.textContent)).toEqual(['Message', 'Edit', 'Request context', 'Handoff'])
    fireEvent.click(within(menu).getByRole('menuitem', { name: 'Message' }))
    expect(handlers.onCompose).toHaveBeenCalledWith('message', MEMBERS[0])
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Actions for R1 Leader' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Edit' }))
    expect(handlers.onEdit).toHaveBeenCalledWith(MEMBERS[0])
    fireEvent.click(screen.getByRole('button', { name: 'Actions for R1 Leader' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Handoff' }))
    expect(handlers.onCompose).toHaveBeenCalledWith('handoff', MEMBERS[0])

    fireEvent.click(trigger)
    const keyed = screen.getAllByRole('menuitem')
    await waitFor(() => expect(document.activeElement).toBe(keyed[0]))
    fireEvent.keyDown(keyed[0], { key: 'ArrowDown' })
    expect(document.activeElement).toBe(keyed[1])
    fireEvent.keyDown(keyed[1], { key: 'ArrowUp' })
    fireEvent.keyDown(keyed[0], { key: 'ArrowUp' })
    expect(document.activeElement).toBe(keyed[keyed.length - 1])
    fireEvent.keyDown(keyed[keyed.length - 1], { key: 'Escape' })
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(document.activeElement).toBe(trigger)
  })

  it('offers Queue inbox check only when a wake path exists and mail waits', () => {
    setOperatorToken('synthetic-roster-key')
    const waiting = member(7, 'R7', 'team-x', { can_nudge: true, unread_count: 1 })
    const handlers = renderTab([waiting, member(8, 'R8', 'team-x', { can_nudge: true })])
    fireEvent.click(screen.getByRole('button', { name: 'Actions for R7' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Queue inbox check' }))
    expect(handlers.onQueueInboxCheck).toHaveBeenCalledWith(waiting)
    fireEvent.click(screen.getByRole('button', { name: 'Actions for R8' }))
    expect(screen.queryByRole('menuitem', { name: 'Queue inbox check' })).not.toBeInTheDocument()
  })

  it('filters the roster by the search text, and shows the empty state', () => {
    render(<TeamTab members={MEMBERS} loading={false} repoSearch="backend" statusFilter="all" onRepoSearchChange={vi.fn()}
      onStatusFilterChange={vi.fn()} onEdit={vi.fn()} onCompose={vi.fn()} onQueueInboxCheck={vi.fn()} />)
    expect(screen.getByText('B2 Product Backend')).toBeInTheDocument()
    expect(screen.queryByText('R1 Leader')).not.toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'major-release-v3' })).not.toBeInTheDocument()
    cleanup()

    render(<TeamTab members={[]} loading={false} repoSearch="" statusFilter="all" onRepoSearchChange={vi.fn()}
      onStatusFilterChange={vi.fn()} onEdit={vi.fn()} onCompose={vi.fn()} onQueueInboxCheck={vi.fn()} />)
    expect(screen.getByText('No participants match the current filters.')).toBeInTheDocument()
  })
})

describe('Roster role actions', () => {
  const own = member(11, 'Own agent', 'team-one', { team_preset_id: 1, can_nudge: true, unread_count: 1 })
  const other = member(12, 'Other agent', 'team-two', { team_preset_id: 2, can_nudge: true, unread_count: 1 })
  const unbound = member(13, 'Unbound agent', null, { can_nudge: true, unread_count: 1 })
  const adminOnly = 'Only an admin can do this.'
  const mailTeam = 'You can address agents only on teams you direct.'
  const notDirector = 'You are not a Director of this team.'
  const keyRequired = 'A Director key is required to queue an inbox check.'

  async function signIn(role: 'member' | 'admin', directed: number[] | null, emergency = false) {
    let directedIds = directed
    fixtureFetch(path => {
      if (path === 'auth/status') return jsonResponse({ signin_enabled: true, device_flow_enabled: false })
      if (path === 'auth/me') return jsonResponse({ role, directed_preset_ids: directedIds })
    })
    if (emergency) setOperatorToken('synthetic-roster-emergency')
    else setUserSession('synthetic-roster-session')
    await refreshAuth()
    return (next: number[]) => act(async () => {
      directedIds = next
      await refreshAuth()
    })
  }

  function openMenu(name: string) {
    fireEvent.click(screen.getByRole('button', { name: `Actions for ${name}` }))
    return within(screen.getByRole('menu', { name: `Actions for ${name}` }))
  }

  function expectBlocked(item: HTMLElement, reason: string) {
    expect(item).toHaveAttribute('aria-disabled', 'true')
    expect(item).toHaveAccessibleDescription(reason)
    expect(document.getElementById(item.getAttribute('aria-describedby') ?? '')).toBeVisible()
  }

  it('lets a signed-in member Director contact and wake their own team only', async () => {
    await signIn('member', [1])
    const handlers = renderTab([own, other], {}, RosterPermissions)
    const edit = openMenu(own.display_name).getByRole('menuitem', { name: 'Edit' })
    expectBlocked(edit, adminOnly)
    fireEvent.click(edit)
    expect(handlers.onEdit).not.toHaveBeenCalled()
    const menu = within(screen.getByRole('menu', { name: `Actions for ${own.display_name}` }))
    fireEvent.click(menu.getByRole('menuitem', { name: 'Message' }))
    expect(handlers.onCompose).toHaveBeenCalledExactlyOnceWith('message', own)
    const ownQueue = openMenu(own.display_name).getByRole('menuitem', { name: 'Queue inbox check' })
    expect(ownQueue).not.toHaveAttribute('aria-disabled')
    expect(ownQueue).not.toHaveAccessibleDescription()
    fireEvent.click(ownQueue)
    expect(handlers.onQueueInboxCheck).toHaveBeenCalledExactlyOnceWith(own)

    const foreign = openMenu(other.display_name)
    const message = foreign.getByRole('menuitem', { name: 'Message' })
    await waitFor(() => expect(message).toHaveFocus())
    await userEvent.keyboard('{Enter}')
    expectBlocked(message, mailTeam)
    for (const action of ['Request context', 'Handoff']) {
      const item = foreign.getByRole('menuitem', { name: action })
      expectBlocked(item, mailTeam)
      fireEvent.click(item)
    }
    const queue = foreign.getByRole('menuitem', { name: 'Queue inbox check' })
    expectBlocked(queue, notDirector)
    fireEvent.click(queue)
    expect(screen.getAllByText(mailTeam)).toHaveLength(1)
    expect(handlers.onCompose).toHaveBeenCalledTimes(1)
    expect(handlers.onQueueInboxCheck).toHaveBeenCalledTimes(1)
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Actions for Other agent' })).toHaveFocus()
  })

  it('lets an admin web session wake only teams they direct and agents without a team', async () => {
    setOperatorToken('synthetic-roster-key')
    const changeTeams = await signIn('admin', [])
    const handlers = renderTab([other, unbound], {}, RosterPermissions)
    let menu = openMenu(other.display_name)
    fireEvent.click(menu.getByRole('menuitem', { name: 'Edit' }))
    expect(handlers.onEdit).toHaveBeenCalledExactlyOnceWith(other)
    menu = openMenu(other.display_name)
    fireEvent.click(menu.getByRole('menuitem', { name: 'Handoff' }))
    expect(handlers.onCompose).toHaveBeenCalledExactlyOnceWith('handoff', other)
    menu = openMenu(other.display_name)
    const queue = menu.getByRole('menuitem', { name: 'Queue inbox check' })
    expectBlocked(queue, notDirector)
    fireEvent.click(queue)
    expect(handlers.onQueueInboxCheck).not.toHaveBeenCalled()

    await changeTeams([2])
    expect(queue).not.toHaveAttribute('aria-disabled')
    fireEvent.click(queue)
    expect(handlers.onQueueInboxCheck).toHaveBeenCalledExactlyOnceWith(other)
    fireEvent.click(screen.getByRole('button', { name: 'Show', exact: true }))
    const unboundQueue = openMenu(unbound.display_name).getByRole('menuitem', { name: 'Queue inbox check' })
    expect(unboundQueue).not.toHaveAttribute('aria-disabled')
    fireEvent.click(unboundQueue)
    expect(handlers.onQueueInboxCheck).toHaveBeenLastCalledWith(unbound)
  })

  it('keeps other actions available when role information is unknown', async () => {
    await signIn('member', null)
    renderTab([other], {}, RosterPermissions)
    const menu = openMenu(other.display_name)
    for (const name of ['Message', 'Edit', 'Request context', 'Handoff', 'Queue inbox check']) {
      const item = menu.getByRole('menuitem', { name })
      expect(item).toBeEnabled()
      expect(item).not.toHaveAttribute('aria-disabled')
    }
  })

  it('explains unavailable wake when the browser has no credential', () => {
    const handlers = renderTab([other])
    const queue = openMenu(other.display_name).getByRole('menuitem', { name: 'Queue inbox check' })
    expectBlocked(queue, keyRequired)
    fireEvent.click(queue)
    expect(handlers.onQueueInboxCheck).not.toHaveBeenCalled()
  })

  it('allows the key wake and keeps it when a browser session takes precedence', async () => {
    await signIn('admin', [], true)
    const handlers = renderTab([other], {}, RosterPermissions)
    const queue = openMenu(other.display_name).getByRole('menuitem', { name: 'Queue inbox check' })
    expect(queue).not.toHaveAttribute('aria-disabled')
    fireEvent.click(queue)
    expect(handlers.onQueueInboxCheck).toHaveBeenCalledExactlyOnceWith(other)

    const previouslyEnabled = openMenu(other.display_name).getByRole('menuitem', { name: 'Queue inbox check' })
    setUserSession('synthetic-incoming-roster-session')
    fireEvent.click(previouslyEnabled)
    expect(handlers.onQueueInboxCheck).toHaveBeenCalledTimes(2)

    await act(async () => { await refreshAuth() })
    expectBlocked(openMenu(other.display_name).getByRole('menuitem', { name: 'Queue inbox check' }), notDirector)
  })
})
