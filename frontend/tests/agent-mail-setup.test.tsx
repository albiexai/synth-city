import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import { ApiHttpError } from '@/lib/api'
import { AgentMailPage } from '@/features/agent-mail/AgentMailPage'
import { HarnessMailDetails, HarnessMailSetup } from '@/features/agent-mail/HarnessMailSetup'
import {
  connectedHarnessNames,
  isCompleteInstallStatus,
  joinNames,
  mailConfirm,
  mailSetupActions,
  mailSetupLine,
  mailSetupState,
  mailTechnicalLines,
} from '@/features/agent-mail/mailSetup'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { clearUserSession, setUserSession } from '@/lib/authHeaders'
import { useAgentMailSetup } from '@/features/agent-mail/useAgentMailSetup'
import type { AgentMailSetup } from '@/features/agent-mail/useAgentMailSetup'
import type { AgentMailInstallStatus, AgentMailSnippets } from '@/types/agentMail'

vi.mock('@/features/agent-mail/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/features/agent-mail/api')>()
  return {
    ...actual,
    fetchAgentMailAuthenticationStatus: vi.fn(),
    fetchAgentMailTeam: vi.fn(),
    fetchAgentMailMessages: vi.fn(),
    fetchAgentMailInstallStatus: vi.fn(),
    fetchAgentMailSnippets: vi.fn(),
  }
})
import { fetchAgentMailAuthenticationStatus, fetchAgentMailInstallStatus, fetchAgentMailMessages, fetchAgentMailSnippets, fetchAgentMailTeam } from '@/features/agent-mail/api'

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

beforeEach(() => {
  setOperatorToken('test-director-key')
  vi.mocked(fetchAgentMailAuthenticationStatus).mockResolvedValue({ director_key_configured: true })
})

const FULL_HOOKS = ['SessionStart', 'UserPromptSubmit', 'SessionEnd', 'PostToolUse', 'PreToolUse']

function status(overrides: Partial<AgentMailInstallStatus> = {}): AgentMailInstallStatus {
  return {
    mail_capability_tokens_required: true,
    pi_cli_available: true,
    pi_mail_ready: true,
    claude_code_hooks: FULL_HOOKS,
    claude_code_hooks_missing: [],
    claude_code_prompt_block_installed: true,
    claude_code_mcp_installed: true,
    codex_cli_available: true,
    codex_mcp_installed: true,
    codex_hooks: ['SessionStart', 'UserPromptSubmit'],
    codex_hooks_missing: [],
    copilot_cli_available: false,
    copilot_mcp_installed: false,
    copilot_hooks: [],
    copilot_hooks_missing: [],
    opencode_cli_available: false,
    opencode_mcp_installed: false,
    opencode_plugin_events: [],
    opencode_plugin_events_missing: [],
    curl_available: true,
    shim_path: '/opt/deck/agent_mail_server.py',
    python_path: '/opt/deck/python',
    synth_city_url: 'http://localhost:8000',
    claude_settings_path: '/home/user/.claude/settings.json',
    claude_mcp_config_path: '/home/user/.claude.json',
    codex_hooks_path: '/home/user/.codex/hooks.json',
    ...overrides,
  }
}

function setup(next: AgentMailInstallStatus | null, overrides: Partial<AgentMailSetup> = {}): AgentMailSetup {
  return {
    status: next, snippets: null, loading: false, reload: vi.fn(), loadSnippets: vi.fn(), run: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  } as AgentMailSetup
}

describe('mailSetupState', () => { // invariant
  it('tells connected, partial and not set up apart for each harness', () => {
    expect(mailSetupState('claude-code', status())).toBe('connected')
    expect(mailSetupState('claude-code', status({ claude_code_hooks: ['SessionStart'], claude_code_hooks_missing: ['PreToolUse'] }))).toBe('partial')
    expect(mailSetupState('claude-code', status({ claude_code_hooks: [], claude_code_hooks_missing: FULL_HOOKS, claude_code_mcp_installed: false }))).toBe('not_set_up')
    expect(mailSetupState('codex-cli', status())).toBe('connected')
    expect(mailSetupState('codex-cli', status({ codex_hooks_missing: ['SessionStart'] }))).toBe('partial')
    expect(mailSetupState('copilot-cli', status())).toBe('not_set_up')
    expect(mailSetupState('copilot-cli', status({ copilot_mcp_installed: true, copilot_hooks_missing: ['x'] }))).toBe('partial')
    expect(mailSetupState('opencode-cli', status({ opencode_mcp_installed: true }))).toBe('connected')
    expect(mailSetupState('pi-cli', status())).toBe('automatic_ready')
    expect(mailSetupState('pi-cli', status({ pi_mail_ready: false }))).toBe('automatic_unavailable')
    const omp = status({ omp_mail_ready: true })
    expect(mailSetupState('omp-cli', omp)).toBe('automatic_ready')
    expect(mailSetupState('omp-cli', status())).toBe('automatic_unavailable')
    expect(mailSetupLine('automatic_ready', 'omp-cli')).toContain('isolated oh-my-pi')
    expect(mailTechnicalLines('omp-cli', status({ omp_mail_reason: 'Pinned runtime missing' })))
      .toContainEqual({ label: 'Reason', value: 'Pinned runtime missing' })
  })

  it('shows an OpenCode 1 setup as needing an update that Set up replaces (#732)', () => {
    const v1 = status({ opencode_mcp_installed: false, opencode_plugin_events: [], opencode_plugin_events_missing: ['session.created'], opencode_plugin_needs_update: true })
    expect(mailSetupState('opencode-cli', v1)).toBe('needs_update')
    expect(mailSetupLine('needs_update')).toBe('Needs update · Set up replaces the older OpenCode setup')
    expect(mailSetupActions('needs_update')).toEqual({ setUp: true, remove: true })
    expect(mailSetupState('opencode-cli', status({ opencode_mcp_installed: true, opencode_plugin_needs_update: false }))).toBe('connected')
    const lines = mailTechnicalLines('opencode-cli', status({ opencode_question_denied: true }))
    expect(lines).toContainEqual({ label: 'Question tool', value: 'denied' })
    expect(mailTechnicalLines('opencode-cli', status({ opencode_question_denied: false }))).toContainEqual({ label: 'Question tool', value: 'not denied' })
    const setup = mailConfirm('opencode-cli', 'setup', status())
    expect(setup.mutations.join('\n')).toContain('mcp.servers.albiex-synth-city-mail')
    expect(setup.mutations.join('\n')).toContain('deny the question tool')
    expect(mailConfirm('opencode-cli', 'remove', status()).mutations.join('\n')).toContain('only if this setup added it')
  })

  it('words the setup line, the actions, the connected names, the technical lines and an incomplete status', () => {
    expect(mailSetupLine('connected')).toBe('✓ Connected · Restart sessions to apply changes')
    expect(mailSetupLine('not_set_up')).toBe('Not set up')
    expect(mailSetupActions('not_set_up')).toEqual({ setUp: true, remove: false })
    expect(mailSetupActions('connected')).toEqual({ setUp: false, remove: true })
    expect(mailSetupActions('partial')).toEqual({ setUp: true, remove: true })
    expect(mailSetupActions('automatic_ready')).toEqual({ setUp: false, remove: false })
    expect(connectedHarnessNames(status())).toEqual(['Claude Code', 'Codex', 'Pi'])
    expect(connectedHarnessNames(null)).toEqual([])
    expect(joinNames(['Claude Code', 'Codex', 'Pi'])).toBe('Claude Code, Codex and Pi')
    expect(joinNames(['Pi'])).toBe('Pi')
    const lines = mailTechnicalLines('claude-code', status({
      claude_code_hooks: FULL_HOOKS.slice(0, 4), claude_code_hooks_missing: ['PreToolUse'], claude_code_prompt_block_installed: false,
    }))
    expect(lines).toContainEqual({ label: 'Hooks', value: '4/5 installed' })
    expect(lines).toContainEqual({ label: 'Question prompt block', value: 'not installed' })
    expect(lines).toContainEqual({ label: 'Hooks file', value: '/home/user/.claude/settings.json' })
    expect(isCompleteInstallStatus(status())).toBe(true)
    expect(isCompleteInstallStatus({})).toBe(false)
    expect(isCompleteInstallStatus(null)).toBe(false)
  })

  it('keeps the confirm texts, names the full product name first, and uses only new environment names', () => {
    expect(mailConfirm('claude-code', 'setup', status())).toMatchObject({
      title: 'Install Agent Mail for Claude Code',
      description: 'A backup is attempted before these user-scope config changes are made.',
    })
    expect(mailConfirm('codex-cli', 'remove', status()).mutations[0]).toBe('Codex CLI: run `codex mcp remove albiex-synth-city-mail`')
    expect(mailConfirm('opencode-cli', 'remove', status()).title).toBe('Remove Agent Mail from OpenCode CLI')
    for (const provider of ['codex-cli', 'copilot-cli', 'muse-cli', 'opencode-cli', 'antigravity-cli'] as const) {
      for (const action of ['setup', 'remove'] as const) {
        expect(mailConfirm(provider, action, status()).description).toContain('before Albiex Synth City')
      }
    }
    for (const provider of ['codex-cli', 'copilot-cli'] as const) {
      const text = mailConfirm(provider, 'setup', status()).mutations.join('\n')
      expect(text).toContain('SYNTH_CITY_URL')
      expect(text).toContain('SYNTH_CITY_PROVIDER')
      expect(text).not.toContain('CLAUDE_DECK_')
    }
  })
})

describe('HarnessMailSetup', () => {
  it.each([
    { mode: 'session', httpStatus: 403, detail: 'admin_required' },
    { mode: 'session', httpStatus: 401, detail: 'operator_token_required' },
    { mode: 'session', httpStatus: 503, detail: 'setup_unavailable' },
    { mode: 'key', httpStatus: 403, detail: 'admin_required' },
  ])('renders unavailable setup after a $mode status read fails with $httpStatus', async ({ mode, httpStatus, detail }) => {
    if (mode === 'session') {
      clearOperatorToken()
      setUserSession('session-fixture')
    }
    vi.mocked(fetchAgentMailInstallStatus).mockRejectedValue(new ApiHttpError(detail, httpStatus, undefined, undefined, undefined, detail))
    function Harness() {
      const current = useAgentMailSetup()
      return <HarnessMailSetup providerId="codex-cli" harnessInstalled setup={current} />
    }
    try {
      render(<Harness />)
      expect(await screen.findByText(/The setup state is unavailable/)).toBeInTheDocument()
      expect(fetchAgentMailInstallStatus).toHaveBeenCalled()
      const keyAction = screen.queryByRole('button', { name: 'Enter the Director key' })
      if (mode === 'session') expect(keyAction).not.toBeInTheDocument()
      else expect(keyAction).toBeInTheDocument()
    } finally {
      clearUserSession()
    }
  })

  it('shows the plain line and the buttons for each state', () => {
    const connected = render(<HarnessMailSetup providerId="claude-code" harnessInstalled setup={setup(status())} />)
    const section = screen.getByRole('region', { name: 'Agent Mail' })
    expect(section.textContent).toContain('Agent Mail: ✓ Connected · Restart sessions to apply changes')
    expect(within(section).getByRole('button', { name: 'Remove' })).toBeInTheDocument()
    expect(within(section).queryByRole('button', { name: 'Set up' })).not.toBeInTheDocument()
    expect(section.textContent).not.toMatch(/\/home\/|\/opt\/|settings\.json|shim|hooks \d/i)
    connected.unmount()

    const notSetUp = render(<HarnessMailSetup providerId="copilot-cli" harnessInstalled setup={setup(status())} />)
    expect(screen.getByRole('button', { name: 'Set up' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument()
    notSetUp.unmount()

    const partial = render(<HarnessMailSetup providerId="codex-cli" harnessInstalled setup={setup(status({ codex_hooks_missing: ['SessionStart'] }))} />)
    expect(screen.getByText(/Needs repair/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Set up' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove' })).toBeInTheDocument()
    partial.unmount()

    const missing = render(<HarnessMailSetup providerId="copilot-cli" harnessInstalled={false} setup={setup(status())} />)
    expect(screen.getByText(/Install the harness first\./)).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
    missing.unmount()

    const pi = render(<HarnessMailSetup providerId="pi-cli" harnessInstalled setup={setup(status())} />)
    expect(screen.getByText(/✓ Ready · Synth City adds it when it launches Pi/)).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
    pi.unmount()

    const loading = render(<HarnessMailSetup providerId="codex-cli" harnessInstalled setup={setup(null, { loading: true })} />)
    expect(screen.getByText(/Checking the setup/)).toBeInTheDocument()
    loading.unmount()
    render(<HarnessMailSetup providerId="codex-cli" harnessInstalled setup={setup(null)} />)
    expect(screen.getByText(/The setup state is unavailable/)).toBeInTheDocument()
  })

  it('shows an upgrade state before harness availability and offers no mutation', () => {
    for (const state of ['incomplete', 'needs_attention'] as const) {
      const view = render(<HarnessMailSetup providerId="codex-cli" harnessInstalled={false} setup={setup(status({
        provider_upgrades: { 'codex-cli': { state, stage: 'old_removed' } },
      }))} />)
      expect(screen.getByText(state === 'incomplete' ? /Upgrade incomplete/ : /Upgrade needs attention/)).toBeInTheDocument()
      expect(screen.queryByText(/Connected/)).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Set up' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument()
      view.unmount()
    }
  })

  it('confirms before it runs, with the Install tab texts, and runs the same action', async () => {
    const run = vi.fn().mockResolvedValue(undefined)
    render(<HarnessMailSetup providerId="copilot-cli" harnessInstalled setup={setup(status(), { run })} />)
    fireEvent.click(screen.getByRole('button', { name: 'Set up' }))
    const dialog = await screen.findByRole('alertdialog')
    expect(within(dialog).getByText('Install Agent Mail for GitHub Copilot CLI')).toBeInTheDocument()
    expect(run).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(run).toHaveBeenCalledWith('copilot-cli', 'setup'))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
  })

  it('keeps the dialog open when the action fails, and does not run on Cancel', async () => {
    const run = vi.fn().mockRejectedValue(new Error('refused'))
    render(<HarnessMailSetup providerId="claude-code" harnessInstalled setup={setup(status(), { run })} />)
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    const dialog = await screen.findByRole('alertdialog')
    expect(within(dialog).getByText('Remove Agent Mail from Claude Code')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(run).toHaveBeenCalledWith('claude-code', 'remove'))
    expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    expect(run).toHaveBeenCalledTimes(1)
  })
})

describe('HarnessMailDetails', () => {
  const snippets: AgentMailSnippets = {
    codex_config_toml: 'codex-config', codex_agents_md: 'codex-agents', copilot_mcp_command: 'copilot-cmd',
    copilot_hooks_json: 'copilot-hooks', opencode_config_json: 'opencode-config', opencode_plugin_js: 'opencode-plugin',
  }

  it('lists the paths and loads the snippets for a managed harness only, and shows nothing without a status', () => {
    const loadSnippets = vi.fn()
    const managed = render(<HarnessMailDetails providerId="codex-cli" setup={setup(status(), { snippets, loadSnippets })} />)
    expect(loadSnippets).toHaveBeenCalled()
    expect(screen.getByText('/home/user/.codex/hooks.json')).toBeInTheDocument()
    expect(screen.getByDisplayValue('codex-config')).toBeInTheDocument()
    expect(screen.getByDisplayValue('codex-agents')).toBeInTheDocument()
    managed.unmount()

    const other = vi.fn()
    const claude = render(<HarnessMailDetails providerId="claude-code" setup={setup(status(), { loadSnippets: other })} />)
    claude.unmount()
    const pi = render(<HarnessMailDetails providerId="pi-cli" setup={setup(status(), { loadSnippets: other })} />)
    pi.unmount()
    expect(other).not.toHaveBeenCalled()

    const { container } = render(<HarnessMailDetails providerId="codex-cli" setup={setup(null)} />)
    expect(container).toBeEmptyDOMElement()
  })
})

describe('Agent Mail page', () => {
  it('links to Harnesses for the setup, with no Install tab, and points the notice there when nothing is set up', async () => {
    vi.mocked(fetchAgentMailTeam).mockResolvedValue({ members: [] })
    vi.mocked(fetchAgentMailMessages).mockResolvedValue([])
    vi.mocked(fetchAgentMailInstallStatus).mockResolvedValue(status())
    const first = render(<MemoryRouter><AgentMailPage /></MemoryRouter>)
    expect(await screen.findByRole('tab', { name: 'Team' })).toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: /install/i })).not.toBeInTheDocument()
    expect(await screen.findByText(/Mail is set up for Claude Code, Codex and Pi/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Manage in Harnesses' })).toHaveAttribute('href', '/harnesses')
    first.unmount()

    vi.mocked(fetchAgentMailInstallStatus).mockResolvedValue(status({
      claude_code_hooks: [], claude_code_hooks_missing: FULL_HOOKS, claude_code_mcp_installed: false,
      codex_mcp_installed: false, codex_hooks: [], pi_mail_ready: false,
    }))
    render(<MemoryRouter><AgentMailPage /></MemoryRouter>)
    const link = await screen.findByRole('link', { name: /Set up in Harnesses/ })
    expect(link).toHaveAttribute('href', '/harnesses')
    expect(screen.queryByText(/Mail is set up for/)).not.toBeInTheDocument()
  })

  it('shows the totals in one compact line with the same numbers', async () => {
    vi.mocked(fetchAgentMailTeam).mockResolvedValue({ members: [
      { id: 1, display_name: 'A', participant_kind: 'repo', status: 'connected', unread_count: 3, pending_count: 2,
        unseen_pending_count: 1, stale_pending_count: 1, can_nudge: false, sessions: [] },
      { id: 2, display_name: 'B', participant_kind: 'repo', status: 'observed', unread_count: 0, pending_count: 0,
        unseen_pending_count: 0, stale_pending_count: 0, can_nudge: false, sessions: [] },
    ] as never })
    vi.mocked(fetchAgentMailMessages).mockResolvedValue([])
    vi.mocked(fetchAgentMailInstallStatus).mockResolvedValue(status())
    render(<MemoryRouter><AgentMailPage /></MemoryRouter>)
    const totals = await screen.findByRole('group', { name: 'Agent Mail totals' })
    await waitFor(() => expect(totals.textContent).toContain('2 participants'))
    expect(totals.textContent).toContain('1 connected')
    expect(totals.textContent).toContain('1 observed only')
    expect(totals.textContent).toContain('3 unread')
    expect(totals.textContent).toContain('2 pending')
    expect(totals.textContent).toContain('1 unseen')
    expect(totals.textContent).toContain('1 stale')
  })

  it('asks for the Director key after a 401 instead of saying Mail is not set up', async () => { // invariant
    vi.mocked(fetchAgentMailTeam).mockResolvedValue({ members: [] })
    vi.mocked(fetchAgentMailMessages).mockResolvedValue([])
    vi.mocked(fetchAgentMailInstallStatus).mockRejectedValue(new ApiHttpError('Refused', 401))
    render(<MemoryRouter><AgentMailPage /></MemoryRouter>)
    expect(await screen.findByText('Enter the Director key to see Agent Mail')).toBeInTheDocument()
    expect(screen.queryByText('Agent setup required')).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /Set up in Harnesses/ })).not.toBeInTheDocument()
  })
})

// #2089 (V1 review 1019): the setup reads go with the session while one is stored. Only the key's own refusal clears
// the stored key; a refused session never does.
describe('Agent Mail setup reads keep the key unless the key itself was refused', () => {
  const refused = (detail: string) => new ApiHttpError(detail, 401, undefined, undefined, undefined, detail)

  it('loads setup status and fallback snippets with a session alone', async () => {
    clearOperatorToken()
    vi.mocked(fetchAgentMailInstallStatus).mockResolvedValue(status())
    vi.mocked(fetchAgentMailSnippets).mockResolvedValue({} as AgentMailSnippets)
    setUserSession('sess-1')
    try {
      const { result } = renderHook(() => useAgentMailSetup())
      await waitFor(() => expect(result.current.loading).toBe(false))
      expect(fetchAgentMailInstallStatus).toHaveBeenCalled()
      expect(result.current.needsKey).toBe(false)
      await act(async () => { await result.current.loadSnippets() })
      expect(fetchAgentMailSnippets).toHaveBeenCalled()
    } finally {
      clearUserSession()
    }
  })

  it('keeps the key prompt closed when a signed-in setup read is forbidden', async () => {
    clearOperatorToken()
    setUserSession('sess-1')
    try {
      vi.mocked(fetchAgentMailInstallStatus).mockRejectedValue(new ApiHttpError('Forbidden', 403))
      const { result } = renderHook(() => useAgentMailSetup())
      await waitFor(() => expect(result.current.loading).toBe(false))
      expect(fetchAgentMailInstallStatus).toHaveBeenCalled()
      expect(result.current.needsKey).toBe(false)
    } finally {
      clearUserSession()
    }
  })

  it('does not recommend a Director key for a session when no key is configured', async () => {
    clearOperatorToken()
    setUserSession('sess-1')
    try {
      vi.mocked(fetchAgentMailAuthenticationStatus).mockResolvedValue({ director_key_configured: false })
      vi.mocked(fetchAgentMailInstallStatus).mockResolvedValue(status())
      const { result } = renderHook(() => useAgentMailSetup())
      await waitFor(() => expect(result.current.loading).toBe(false))
      expect(result.current.recommendKey).toBe(false)
    } finally {
      clearUserSession()
    }
  })

  it('a refused session keeps the stored key', async () => {
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    try {
      vi.mocked(fetchAgentMailInstallStatus).mockRejectedValue(refused('user_session_invalid'))
      renderHook(() => useAgentMailSetup())
      await waitFor(() => expect(fetchAgentMailInstallStatus).toHaveBeenCalled())
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
      expect(getOperatorToken()).toBe('stored-key')
    } finally {
      clearUserSession()
    }
  })

  it('entering a key after a refused session does not clear the untested stored key', async () => {
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    try {
      vi.mocked(fetchAgentMailInstallStatus).mockRejectedValue(refused('user_session_invalid'))
      const { result } = renderHook(() => useAgentMailSetup())
      await waitFor(() => expect(fetchAgentMailInstallStatus).toHaveBeenCalled())
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
      await act(async () => { await result.current.enterKey() })
      expect(getOperatorToken()).toBe('stored-key')
    } finally {
      clearUserSession()
    }
  })

  it('a refused session asks for no Director key: signing in again answers it (#2214, R4)', async () => {
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    try {
      vi.mocked(fetchAgentMailInstallStatus).mockRejectedValue(refused('user_session_invalid'))
      const { result } = renderHook(() => useAgentMailSetup())
      await waitFor(() => expect(fetchAgentMailInstallStatus).toHaveBeenCalled())
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
      expect(result.current.needsKey).toBe(false)
      expect(getOperatorToken()).toBe('stored-key')
    } finally {
      clearUserSession()
    }
  })

  it('with no session, a refused key is cleared as before', async () => {
    setOperatorToken('stored-key')
    vi.mocked(fetchAgentMailInstallStatus).mockRejectedValue(refused('operator_token_invalid'))
    renderHook(() => useAgentMailSetup())
    await waitFor(() => expect(fetchAgentMailInstallStatus).toHaveBeenCalled())
    await waitFor(() => expect(getOperatorToken()).toBeNull())
  })
})
