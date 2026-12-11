import { MemoryRouter } from 'react-router-dom'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentMailPage } from '@/features/agent-mail/AgentMailPage'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { ApiHttpError } from '@/lib/api'
import { setUserSession } from '@/lib/authHeaders'
import { refreshCredentials } from '@/features/auth/useSession'
import { useOperatorTokenFlow } from '@/features/agent-teams/useOperatorTokenFlow'
import type { AgentMailInstallStatus, MailMemberResponse } from '@/types/agentMail'

// #763: while the Director key is needed and not given, the Team list says so.
// It never says "Loading participants..." for a read that has not started.

vi.mock('@/features/agent-mail/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/features/agent-mail/api')>(),
  fetchAgentMailAuthenticationStatus: vi.fn(),
  fetchAgentMailTeam: vi.fn(),
  fetchAgentMailMessages: vi.fn(),
  fetchAgentMailInstallStatus: vi.fn(),
}))
vi.mock('@/features/agent-teams/useOperatorTokenFlow', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/features/agent-teams/useOperatorTokenFlow')>()
  return { ...actual, useOperatorTokenFlow: vi.fn(actual.useOperatorTokenFlow) }
})
import { fetchAgentMailAuthenticationStatus, fetchAgentMailInstallStatus, fetchAgentMailMessages, fetchAgentMailTeam } from '@/features/agent-mail/api'

const KEY_MESSAGE = 'Enter the Director key to see participants'
const LOADING_LABEL = 'Loading participants...'

const installStatus = {
  mail_capability_tokens_required: true,
  claude_code_hooks: [], claude_code_hooks_missing: [], claude_code_mcp_installed: false,
  codex_mcp_installed: false, codex_hooks: [], codex_hooks_missing: [],
  copilot_hooks: [], copilot_hooks_missing: [], opencode_plugin_events: [], opencode_plugin_events_missing: [],
} as AgentMailInstallStatus

const participant = {
  id: 1, identity_key: 'slot:1', repo_id: 'r', repo_path: '/work/repo', repo_name: 'repo',
  display_name: 'R1 Leader', participant_kind: 'team_slot', team_preset_name: 'synth-city-v4.1', role: 'implementer', status: 'connected',
  unread_count: 0, pending_count: 0, unseen_pending_count: 0, stale_pending_count: 0,
  can_nudge: false, sessions: [], agent_status: null,
} as MailMemberResponse

// A token flow whose key vanishes after it is given: the key is stored when refreshAll checks it,
// and gone when the protected reads start. Only the early returns can then clear loading.
const flowThatLosesTheKey = {
  directorCredential: { kind: 'key' as const, token: 'key-that-just-vanished' },
  requestToken: async () => {
    clearOperatorToken()
    return { kind: 'key' as const, token: 'key-that-just-vanished' }
  },
  clearStoredToken: () => undefined,
  withOperatorToken: async <Result,>(action: (token: { kind: 'key'; token: string }) => Promise<Result>) =>
    action({ kind: 'key', token: 'key-that-just-vanished' }),
  tokenDialog: null,
}

beforeEach(async () => {
  sessionStorage.clear()
  vi.clearAllMocks()
  const actual = await vi.importActual<typeof import('@/features/agent-teams/useOperatorTokenFlow')>('@/features/agent-teams/useOperatorTokenFlow')
  vi.mocked(useOperatorTokenFlow).mockImplementation(actual.useOperatorTokenFlow)
  vi.mocked(fetchAgentMailAuthenticationStatus).mockResolvedValue({ director_key_configured: true })
  vi.mocked(fetchAgentMailTeam).mockResolvedValue({ members: [participant] })
  vi.mocked(fetchAgentMailMessages).mockResolvedValue([])
  vi.mocked(fetchAgentMailInstallStatus).mockResolvedValue(installStatus)
})
afterEach(() => {
  sessionStorage.clear()
})

function renderPage() {
  return render(<MemoryRouter><AgentMailPage /></MemoryRouter>)
}

describe('Agent Mail Team list while the Director key is needed', () => { // invariant
  it('names the Director key on load without opening a dialog, not a loading label', async () => {
    renderPage()
    expect(await screen.findByText(KEY_MESSAGE)).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.queryByText(LOADING_LABEL)).not.toBeInTheDocument()
    expect(fetchAgentMailTeam).not.toHaveBeenCalled()
  })

  it('keeps the key message after the dialog is dismissed, with a button that reopens it', async () => {
    renderPage()
    await screen.findByText(KEY_MESSAGE)
    fireEvent.click(screen.getByRole('button', { name: 'Enter the Director key' }))
    const dialog = await screen.findByRole('dialog', { name: 'Director key' })
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(dialog).not.toBeInTheDocument())
    expect(screen.getByText(KEY_MESSAGE)).toBeInTheDocument()
    expect(screen.queryByText(LOADING_LABEL)).not.toBeInTheDocument()
    expect(screen.queryByText('No participants match the current filters.')).not.toBeInTheDocument()
    expect(fetchAgentMailTeam).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Enter the Director key' }))
    expect(await screen.findByRole('dialog', { name: 'Director key' })).toBeInTheDocument()
  })

  it('loads the participants and drops the key message once a key is supplied', async () => {
    renderPage()
    await screen.findByText(KEY_MESSAGE)
    fireEvent.click(screen.getByRole('button', { name: 'Enter the Director key' }))
    const dialog = await screen.findByRole('dialog', { name: 'Director key' })
    fireEvent.change(dialog.querySelector('input')!, { target: { value: 'fresh-director-key' } })
    fireEvent.click(screen.getByRole('button', { name: 'Use key' }))

    await waitFor(() => expect(fetchAgentMailTeam).toHaveBeenCalledTimes(1))
    expect(await screen.findByText('R1 Leader')).toBeInTheDocument()
    expect(screen.queryByText(KEY_MESSAGE)).not.toBeInTheDocument()
    expect(screen.queryByText(LOADING_LABEL)).not.toBeInTheDocument()
  })

  it('shows no key message when the installation needs no Director key', async () => {
    vi.mocked(fetchAgentMailAuthenticationStatus).mockResolvedValue({ director_key_configured: false })
    renderPage()
    expect(await screen.findByText('R1 Leader')).toBeInTheDocument()
    expect(screen.queryByText(KEY_MESSAGE)).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
})

describe('Agent Mail loading state after an early return', () => { // invariant
  it('leaves loading false when the protected reads return early', async () => {
    vi.mocked(useOperatorTokenFlow).mockImplementation(() => flowThatLosesTheKey)
    renderPage()
    const enter = await screen.findByRole('button', { name: 'Enter the Director key' })
    // The key is cleared as it is given, so refreshAll returns before any protected read starts.
    await act(async () => { fireEvent.click(enter) })
    expect(screen.getByText(KEY_MESSAGE)).toBeInTheDocument()
    expect(screen.queryByText(LOADING_LABEL)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Refresh' })).toBeEnabled()
    expect(fetchAgentMailTeam).not.toHaveBeenCalled()
    expect(fetchAgentMailInstallStatus).not.toHaveBeenCalled()
  })

  it('leaves loading false when a background poll returns early because the key is gone', async () => {
    // The first read is still in flight when the key vanishes and the 5-second poll runs.
    setOperatorToken('director-key-for-the-first-read')
    vi.mocked(fetchAgentMailTeam).mockReturnValue(new Promise(() => undefined))
    const interval = vi.spyOn(window, 'setInterval')
    renderPage()
    await waitFor(() => expect(fetchAgentMailTeam).toHaveBeenCalledTimes(1))
    expect(screen.getByText(LOADING_LABEL)).toBeInTheDocument()

    clearOperatorToken()
    for (const [callback] of interval.mock.calls) {
      if (typeof callback === 'function') await act(async () => { callback() })
    }
    expect(fetchAgentMailTeam).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(LOADING_LABEL)).not.toBeInTheDocument()
    interval.mockRestore()
  })
})

// #2089 (V1 review 1019): the protected reads go with the session while one is stored. Only the key's own refusal
// clears the stored key; a refused session stops the reads but keeps the key and asks for none.
describe('Agent Mail protected reads keep the key unless the key itself was refused', () => {
  const refused = (detail: string) => new ApiHttpError(detail, 401, undefined, undefined, undefined, detail)

  it('loads participants, messages and install status with a session alone', async () => {
    setUserSession('sess-1')
    renderPage()
    await waitFor(() => expect(fetchAgentMailTeam).toHaveBeenCalled())
    expect(fetchAgentMailMessages).toHaveBeenCalled()
    expect(fetchAgentMailInstallStatus).toHaveBeenCalled()
    expect(screen.queryByText(KEY_MESSAGE)).not.toBeInTheDocument()
  })

  it('dismisses the stale key message when the tab gains a session', async () => {
    renderPage()
    expect(await screen.findByText(KEY_MESSAGE)).toBeInTheDocument()
    act(() => { setUserSession('sess-1'); refreshCredentials() })
    expect(screen.queryByText(KEY_MESSAGE)).not.toBeInTheDocument()
  })

  it('hides the configure-key notice for a session in an installation with no key configured', async () => {
    setUserSession('sess-1')
    vi.mocked(fetchAgentMailAuthenticationStatus).mockResolvedValue({ director_key_configured: false })
    renderPage()
    await waitFor(() => expect(fetchAgentMailInstallStatus).toHaveBeenCalled())
    expect(screen.queryByText(/Set a Director key to protect/)).not.toBeInTheDocument()
  })

  it('a refused session keeps the stored key and asks for no key', async () => {
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    vi.mocked(fetchAgentMailTeam).mockRejectedValue(refused('user_session_invalid'))
    renderPage()
    await waitFor(() => expect(fetchAgentMailTeam).toHaveBeenCalled())
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
    expect(getOperatorToken()).toBe('stored-key')
    expect(screen.queryByText(KEY_MESSAGE)).not.toBeInTheDocument()
  })

  it('with no session, a refused key is cleared as before', async () => {
    setOperatorToken('stored-key')
    vi.mocked(fetchAgentMailTeam).mockRejectedValue(refused('operator_token_invalid'))
    renderPage()
    await waitFor(() => expect(fetchAgentMailTeam).toHaveBeenCalled())
    await waitFor(() => expect(getOperatorToken()).toBeNull())
  })
})
