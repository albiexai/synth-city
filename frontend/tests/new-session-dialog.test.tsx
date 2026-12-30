import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { NewSessionDialog } from '../src/features/cc-bridge/NewSessionDialog'
import { KillSessionDialog } from '../src/features/cc-bridge/KillSessionDialog'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { ApiHttpError } from '../src/lib/api'
import { killSession, spawnSession } from '../src/features/cc-bridge/api'

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

// The Radix select needs pointer events that jsdom lacks. A native select keeps the same values and options.
vi.mock('../src/components/ui/select', () => ({
  Select: ({ value, onValueChange, children }: { value: string; onValueChange: (value: string) => void; children: React.ReactNode }) => (
    <select value={value} onChange={event => onValueChange(event.target.value)}><option value="" hidden />{children}</select>
  ),
  SelectTrigger: () => null,
  SelectValue: () => null,
  SelectContent: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  SelectItem: ({ value, children }: { value: string; children: React.ReactNode }) => <option value={value}>{children}</option>,
}))
vi.mock('../src/features/cc-bridge/api', () => ({ spawnSession: vi.fn(), killSession: vi.fn() }))
vi.mock('../src/hooks/useSessionsApi', () => ({ useSessionsApi: () => ({ listSessions: vi.fn().mockResolvedValue({ sessions: [] }) }) }))
vi.mock('../src/hooks/useProviders', () => ({
  fetchProviderLaunchOptions: vi.fn().mockResolvedValue({ provider: 'claude-code', bedrock_supported: false, fields: [] }),
}))
vi.mock('../src/contexts/ProviderContext', () => ({
  useOptionalProviderContext: () => undefined,
  useProviderContext: () => ({
    selectedProviderId: 'claude-code',
    providers: [{ id: 'claude-code', display_name: 'Claude Code', installed: true }, { id: 'codex-cli', display_name: 'Codex CLI', installed: true }, { id: 'muse-cli', display_name: 'Muse Code', installed: true }, { id: 'antigravity-cli', display_name: 'Antigravity CLI', installed: true }, { id: 'opencode-cli', display_name: 'OpenCode CLI', installed: true }, { id: 'omp-cli', display_name: 'oh-my-pi', installed: true }],
  }),
}))
const folders = vi.hoisted(() => ({ value: [] as Array<{ path: string; name: string; source: 'team' | 'tracked'; detail?: string }> }))
vi.mock('../src/contexts/ProjectContext', () => ({ useProjectContext: () => ({ knownFolders: folders.value, projects: [], activeProject: null }) }))

const TEAM = '/work/demo/team-checkout'
const TRACKED = '/work/demo/other-app'

function open(onSpawned = vi.fn(), onOpenChange = vi.fn()) {
  render(<MemoryRouter><NewSessionDialog open onOpenChange={onOpenChange} onSpawned={onSpawned} /></MemoryRouter>)
  return { onSpawned, onOpenChange }
}
// Order of the selects: Harness, Start, Folder.
const selects = () => screen.getAllByRole('combobox') as HTMLSelectElement[]

beforeEach(() => {
  vi.clearAllMocks()
  clearOperatorToken()
  folders.value = [{ path: TEAM, name: 'team-checkout', source: 'team', detail: 'F3' }, { path: TRACKED, name: 'other-app', source: 'tracked' }]
  vi.mocked(spawnSession).mockResolvedValue({ tmux_target: 'deck:1.0' } as never)
})
afterEach(() => { cleanup(); clearOperatorToken() })

describe('KillSessionDialog', () => { // invariant
  it('names the full product name first when the Director key is rejected', async () => {
    setOperatorToken('token-123')
    // The backend refuses a key with 401 operator_token_invalid (#2089: only that outcome clears the stored key).
    vi.mocked(killSession).mockRejectedValue(new ApiHttpError('unauthorized', 401, undefined, undefined, undefined, 'operator_token_invalid'))
    render(<MemoryRouter><KillSessionDialog open onOpenChange={() => {}} session={{ session_name: 'deck:1.0' } as never} onKilled={() => {}} /></MemoryRouter>)
    fireEvent.click(screen.getByRole('button', { name: 'Kill' }))
    expect(await screen.findByText('The Albiex Synth City Director key was rejected. Enter a valid key and retry.')).toBeInTheDocument()
  })
})

describe('NewSessionDialog', () => {
  it('has no token field and says that the session is not part of a team', () => { // invariant
    open()

    expect(screen.queryByLabelText(/token/i)).toBeNull()
    expect(screen.queryByLabelText(/Director key/i)).toBeNull()
    expect(screen.getByText(/Starts a one-off session that is not part of a team/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Teams' })).toHaveAttribute('href', '/teams')
    expect(screen.getByRole('heading', { name: 'New session' })).toBeInTheDocument()
  })

  it('uses plain names for the start choices', () => { // invariant
    open()

    expect(within(selects()[1]).getByRole('option', { name: 'New session' })).toBeInTheDocument()
    expect(within(selects()[1]).getByRole('option', { name: 'New session in a separate copy (worktree)' })).toBeInTheDocument()
    expect(within(selects()[1]).getByRole('option', { name: 'Resume a previous session' })).toBeInTheDocument()
    expect(screen.queryByText('Plain')).toBeNull()
  })

  it('lists team checkouts first and launches without typing a path', async () => { // invariant
    setOperatorToken('stored-key')
    const { onSpawned, onOpenChange } = open()

    const folder = selects()[2]
    const options = within(folder).getAllByRole('option').map(option => option.textContent)
    expect(options).toEqual([`${TEAM} (team checkout)`, TRACKED, 'Other folder…'])
    fireEvent.change(folder, { target: { value: TEAM } })
    expect(screen.queryByLabelText('Folder path')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Start session' }))

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(1))
    expect(vi.mocked(spawnSession).mock.calls[0][0]).toMatchObject({ provider: 'claude-code', directory: TEAM, mode: 'plain' })
    expect(vi.mocked(spawnSession).mock.calls[0][1]).toEqual({ kind: 'key', token: 'stored-key' })
    await waitFor(() => expect(onSpawned).toHaveBeenCalledWith('deck:1.0'))
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it('offers Muse Code only a new or resumed session and sends no remembered platform', async () => { // invariant
    localStorage.setItem('cc-bridge.platform', JSON.stringify({ platform: 'bedrock', aws_region: 'eu-west-1' }))
    setOperatorToken('stored-key')
    open()
    fireEvent.change(selects()[0], { target: { value: 'muse-cli' } })

    expect(within(selects()[1]).getAllByRole('option').map(option => option.textContent).filter(Boolean)).toEqual(['New session', 'Resume a previous session'])
    fireEvent.change(selects()[2], { target: { value: TEAM } })
    fireEvent.click(screen.getByRole('button', { name: 'Start session' }))

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(1))
    const request = vi.mocked(spawnSession).mock.calls[0][0]
    expect(request).toMatchObject({ provider: 'muse-cli', mode: 'plain' })
    expect(JSON.stringify(request)).not.toMatch(/bedrock|aws_region/)
  })

  it('starts an Antigravity CLI session with only its own modes and no platform', async () => { // invariant
    setOperatorToken('stored-key')
    open()
    fireEvent.change(selects()[0], { target: { value: 'antigravity-cli' } })

    expect(within(selects()[1]).getAllByRole('option').map(option => option.textContent).filter(Boolean)).toEqual(['New session', 'Resume a previous session'])
    fireEvent.change(selects()[2], { target: { value: TEAM } })
    fireEvent.change(screen.getByLabelText('Initial Prompt'), { target: { value: 'check the inbox' } })
    fireEvent.click(screen.getByRole('button', { name: 'Start session' }))

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(1))
    const request = vi.mocked(spawnSession).mock.calls[0][0]
    expect(request).toMatchObject({ provider: 'antigravity-cli', mode: 'plain', prompt: 'check the inbox' })
    expect(JSON.stringify(request)).not.toMatch(/bedrock|aws_region|platform|use_last/)
  })

  it('resumes oh-my-pi only by an exact session reference', async () => { // invariant
    setOperatorToken('stored-key')
    open()
    fireEvent.change(selects()[0], { target: { value: 'omp-cli' } })
    fireEvent.change(selects()[1], { target: { value: 'resume' } })
    fireEvent.change(selects()[2], { target: { value: TEAM } })

    const start = screen.getByRole('button', { name: 'Start session' })
    const session = screen.getByLabelText('oh-my-pi session ID or file')
    fireEvent.change(session, { target: { value: 'last' } })
    expect(start).toBeDisabled()
    fireEvent.change(session, { target: { value: '0193cb99-620c-71cc-92db-282365a6c38d' } })
    expect(start).toBeEnabled()
    const exactPath = '/private/test/sessions/2026-12-05_0193cb99-620c-71cc-92db-282365a6c38d.jsonl'
    fireEvent.change(session, { target: { value: exactPath } })
    fireEvent.click(start)

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(1))
    const request = vi.mocked(spawnSession).mock.calls[0][0]
    expect(request).toMatchObject({ provider: 'omp-cli', mode: 'resume', session_id: exactPath })
    expect(request).not.toHaveProperty('use_last')
  })

  it('resumes an Antigravity CLI member only by its exact conversation id', async () => { // invariant
    setOperatorToken('stored-key')
    open()
    fireEvent.change(selects()[0], { target: { value: 'antigravity-cli' } })
    fireEvent.change(selects()[1], { target: { value: 'resume' } })
    fireEvent.change(selects()[2], { target: { value: TEAM } })

    const start = screen.getByRole('button', { name: 'Start session' })
    expect(start).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Antigravity conversation ID'), { target: { value: 'last' } })
    expect(start).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Antigravity conversation ID'), { target: { value: 'E6A5A8D6-8A84-4090-B249-33A98C43F756' } })
    expect(start).toBeDisabled()
    fireEvent.change(screen.getByLabelText('Antigravity conversation ID'), { target: { value: 'e6a5a8d6-8a84-4090-b249-33a98c43f756' } })
    expect(start).toBeEnabled()
    fireEvent.click(start)

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(1))
    const request = vi.mocked(spawnSession).mock.calls[0][0]
    expect(request).toMatchObject({ provider: 'antigravity-cli', mode: 'resume', session_id: 'e6a5a8d6-8a84-4090-b249-33a98c43f756' })
    expect(request).not.toHaveProperty('use_last')
  })

  it('resumes an OpenCode member only by its exact ses… session id, never "use last"', async () => { // invariant
    setOperatorToken('stored-key')
    open()
    fireEvent.change(selects()[0], { target: { value: 'opencode-cli' } })
    fireEvent.change(selects()[1], { target: { value: 'resume' } })
    fireEvent.change(selects()[2], { target: { value: TEAM } })

    expect(screen.queryByRole('checkbox', { name: /Use last OpenCode session/ })).not.toBeInTheDocument()
    const start = screen.getByRole('button', { name: 'Start session' })
    expect(start).toBeDisabled()
    fireEvent.change(screen.getByLabelText('OpenCode session ID'), { target: { value: '0b5b3c1e-uuid' } })
    expect(start).toBeDisabled()
    fireEvent.change(screen.getByLabelText('OpenCode session ID'), { target: { value: 'ses_e2e111c0dffe5XAqhRWBFFBZDf' } })
    expect(start).toBeEnabled()
    fireEvent.click(start)

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(1))
    const request = vi.mocked(spawnSession).mock.calls[0][0]
    expect(request).toMatchObject({ provider: 'opencode-cli', mode: 'resume', session_id: 'ses_e2e111c0dffe5XAqhRWBFFBZDf' })
    expect(request).not.toHaveProperty('use_last')
  })

  it('shows the path field only for "Other folder…" or when no folder is known', () => { // invariant
    open()
    fireEvent.change(selects()[2], { target: { value: '__other_folder__' } })
    expect(screen.getByLabelText('Folder path')).toBeInTheDocument()
    cleanup()

    folders.value = []
    open()
    expect(screen.getByLabelText('Folder path')).toBeInTheDocument()
  })

  it('asks for the Director key in the shared dialog only when Start needs it, then launches with it', async () => { // invariant
    const user = userEvent.setup()
    open()
    fireEvent.change(selects()[2], { target: { value: TEAM } })

    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dialog = await screen.findByRole('dialog', { name: 'Director key' })
    expect(within(dialog).getByText(/Synth City needs the key to start a session\./)).toBeInTheDocument()
    expect(spawnSession).not.toHaveBeenCalled()

    await user.type(within(dialog).getByLabelText(/Director key/), 'new-key{Enter}')

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(1))
    expect(vi.mocked(spawnSession).mock.calls[0][1]).toEqual({ kind: 'key', token: 'new-key' })
    expect(getOperatorToken()).toBe('new-key')
  })

  it('asks again once after a rejected key and shows no key in an error', async () => { // invariant
    const user = userEvent.setup()
    setOperatorToken('old-key')
    vi.mocked(spawnSession).mockRejectedValueOnce(new ApiHttpError('operator_token_invalid', 401))
    open()
    fireEvent.change(selects()[2], { target: { value: TEAM } })

    await user.click(screen.getByRole('button', { name: 'Start session' }))
    const dialog = await screen.findByRole('dialog', { name: 'Director key' })
    expect(within(dialog).getByRole('alert')).toHaveTextContent('The Director key was rejected')
    await user.type(within(dialog).getByLabelText(/Director key/), 'good-key{Enter}')

    await waitFor(() => expect(spawnSession).toHaveBeenCalledTimes(2))
    expect(vi.mocked(spawnSession).mock.calls[1][1]).toEqual({ kind: 'key', token: 'good-key' })
    expect(document.body.textContent).not.toContain('old-key')
  })

  it('keeps "Skip permission prompts" off by default with its warning', () => { // invariant
    open()

    expect(screen.getByRole('checkbox', { name: 'Skip permission prompts' })).not.toBeChecked()
    expect(screen.getByText('Runs tools without asking')).toBeInTheDocument()
  })
})
