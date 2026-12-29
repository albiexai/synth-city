import '@testing-library/jest-dom/vitest'
import type { ComponentProps } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { AgentTeamPreset, GithubWorkItem, TeamGithubScope } from '@/types/agentTeams'
import { AutonomyPanel } from './AutonomyPanel'
import { clearOperatorToken, setOperatorToken } from './operatorAuth'
import { clearUserSession, setUserSession } from '@/lib/authHeaders'

vi.mock('./BacklogCoordination', () => ({ BacklogCoordination: () => null }))
vi.mock('./WorkPublicationPanel', () => ({ WorkPublicationPanel: () => null }))
vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>()
  return { ...actual, fetchGithubRecoveryGateActive: vi.fn().mockResolvedValue({ active: false }) }
})

type PanelProps = ComponentProps<typeof AutonomyPanel>

const preset: AgentTeamPreset = {
  id: 1,
  name: 'Test team',
  created_at: '2026-09-29T12:00:00Z',
  updated_at: '2026-09-29T12:00:00Z',
  autonomy_enabled: false,
  slots: [],
}

const scope: TeamGithubScope = {
  id: 2,
  preset_id: 1,
  repo_owner: 'example',
  repo_name: 'project',
  repo_path: '/tmp/project',
  dispatch_label: 'synth-city-v43-ready',
  design_label: 'synth-city-v43-design',
  merge_policy: 'human',
  github_auth_mode: 'app',
  github_auth_configured: true,
  github_poll_token_configured: true,
  max_approval_rounds: 3,
  max_concurrent_dispatched: 3,
  max_verification_retries: 2,
  max_auto_merges_per_day: 5,
  base_ref: 'origin/HEAD',
  builds_out_of_tree: false,
  build_dir_template: 'build',
  build_command_hint: 'meson compile',
  max_build_parallelism: 4,
  continuation_enabled: false,
  max_continuation_revisions: 3,
  max_continuation_failed_heads: 8,
  max_failed_heads_per_revision: 1,
  max_scope_paths: 4,
  max_scope_commands: 8,
  enabled: true,
  created_at: '2026-09-29T12:00:00Z',
  updated_at: '2026-09-29T12:00:00Z',
}

function dispatchedItem(id: number): GithubWorkItem {
  return {
    id,
    scope_id: 2,
    repo_owner: 'example',
    repo_name: 'project',
    issue_number: 900 + id,
    issue_title: `Item ${id}`,
    issue_url: `https://github.com/example/project/issues/${900 + id}`,
    github_updated_at: '2026-09-29T12:00:00Z',
    issue_type: 'code',
    dispatch_status: 'dispatched',
    approval_round_count: 0,
    retry_count: 0,
    active_scope_revision: 0,
    attempt_phase: 'implementation',
    diagnostic_retry_count: 0,
    retry_allowed: false,
    created_at: '2026-09-29T12:00:00Z',
    updated_at: '2026-09-29T12:00:00Z',
  }
}

function renderPanel(overrides: Partial<PanelProps> = {}) {
  const props: PanelProps = {
    preset,
    scopes: [scope],
    workItems: [dispatchedItem(1), dispatchedItem(2)],
    loading: false,
    refreshing: false,
    lastRefreshedAt: null,
    loadError: null,
    onRefresh: vi.fn().mockResolvedValue(undefined),
    onToggleAutonomy: vi.fn().mockResolvedValue(undefined),
    onSetDispatchPause: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  }
  return render(
    <MemoryRouter>
      <AutonomyPanel {...props} />
    </MemoryRouter>
  )
}

it('hides the Director key control and hint while the session is active, even with a stored key', () => {
  setOperatorToken('key-fixture')
  setUserSession('session-fixture')
  try {
    renderPanel()
    expect(screen.queryByRole('button', { name: /Director key/ })).not.toBeInTheDocument()
    expect(screen.queryByText('Director key set for this tab')).not.toBeInTheDocument()
  } finally {
    clearUserSession()
    clearOperatorToken()
  }
})

it.each(['session', 'key'])('shows autonomy setup instructions with %s credentials', (mode) => {
  setOperatorToken('key-fixture')
  if (mode === 'session') setUserSession('session-fixture')
  try {
    renderPanel({ scopes: [] })
    expect(screen.getByRole('heading', { name: 'Before you enable autonomy' })).toBeInTheDocument()
    expect(screen.getByText(/Add a repository with an existing primary checkout/)).toBeInTheDocument()
    const keyAdvice = screen.queryByText(/The Director key protects roster and watched-repo settings/)
    if (mode === 'session') expect(keyAdvice).not.toBeInTheDocument()
    else expect(keyAdvice).toBeInTheDocument()
  } finally {
    clearUserSession()
    clearOperatorToken()
  }
})

it.each([
  ['the repository is disabled', false, true, true],
  ['team automation is off', true, false, true],
  ['both are on', true, true, false],
])('links a repository card to its saved setup step when %s', (_case, enabled, autonomy, shown) => {
  renderPanel({ preset: { ...preset, autonomy_enabled: autonomy }, scopes: [{ ...scope, enabled }] })
  const link = screen.queryByRole('link', { name: 'Finish setup: start the agents and switch on' })
  if (shown) expect(link?.getAttribute('href')).toBe('/repositories/new?scope_id=2')
  else expect(link).toBeNull()
})

describe('AutonomyPanel item count', () => { // invariant
  it('words the count by total (truncated, complete, unknown never zero, empty) and links each watched scope to its workspaces', () => {
    const cases: [Partial<PanelProps>, string][] = [
      [{ workItemTotal: 137 }, '2 of 137 items · 2 active (counts are for loaded items only)'],
      [{ workItemTotal: 2 }, '2 items · 2 active'],
      [{ workItemTotal: null }, '2 items · 2 active'],
      [{ workItems: [], workItemTotal: 0 }, '0 items · 0 active'],
    ]
    for (const [overrides, text] of cases) {
      const { unmount } = renderPanel(overrides)
      expect(screen.queryByText(text)).not.toBeNull()
      unmount()
    }

    renderPanel({ scopes: [scope, { ...scope, id: 7, repo_name: 'other' }] })
    expect(screen.getByRole('link', { name: 'Workspaces for example/project' }))
      .toHaveAttribute('href', '/repositories/2#workspaces')
    expect(screen.getByRole('link', { name: 'Workspaces for example/other' }))
      .toHaveAttribute('href', '/repositories/7#workspaces')
  })
})
