import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { ExternalActorsPage } from '../src/features/agent-mail/ExternalActorsPage'
import { AgentTeamsPage } from '../src/features/agent-teams/AgentTeamsPage'
import { DeliveryPolicyDialog } from '../src/features/agent-teams/DeliveryPolicyDialog'
import { RequiredChecksDialog } from '../src/features/agent-teams/RequiredChecksDialog'
import { ScopeLimitsDialog } from '../src/features/agent-teams/ScopeLimitsDialog'
import { ContinuationPolicyDialog } from '../src/features/agent-teams/ScopeSettingsDialogs'
import { SupervisorBindingDialog } from '../src/features/agent-teams/SupervisorBindingDialog'
import { useDeliveryRevisions } from '../src/features/agent-teams/useDeliveryPolicy'
import { NeedsALookPanel } from '../src/features/factory/NeedsALookPanel'
import type { TeamGithubScope } from '../src/types/agentTeams'
import { SessionCard } from '../src/features/cc-bridge/SessionCard'
import { fetchAgentMailTeam, queueAgentMailInboxCheck } from '../src/features/agent-mail/api'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { fetchMailWakeAttempts, fetchTerminalToken, pasteBridgeAttachment, updateMailWakeParticipation } from '../src/features/cc-bridge/api'
import { KillSessionDialog } from '../src/features/cc-bridge/KillSessionDialog'
import { useTerminal } from '../src/features/cc-bridge/useTerminal'
import { AuditMetricsPage } from '../src/features/factory/AuditMetricsPanel'
import { directorFailure } from '../src/features/factory/components/campaign/CampaignFinish'
import { ProtectedRemedies } from '../src/features/factory/components/ProtectedRemedies'
import { ApiHttpError, apiClient, keyWasRefused, resetRequestTracking } from '../src/lib/api'
import { clearUserSession, setUserSession } from '../src/lib/authHeaders'

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

// #2089 (S3-b1a, V2 review 274): one failing test per Director-credential guard outside the shared key flow. Each case
// runs with a session and a stored Director key present, unless it says otherwise, and drives the real page or function
// with fetch faked. Session first: the session header alone is sent and the key is kept. A refused session: the key is
// kept and no key prompt opens. Nothing here reaches a network or a real terminal.

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    options = {}
    cols = 80
    rows = 24
    loadAddon() {}
    open() {}
    attachCustomKeyEventHandler() {}
    onData() { return { dispose() {} } }
    onResize() { return { dispose() {} } }
    clear() {}
    write() {}
    focus() {}
    dispose() {}
  },
}))
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { fit() {} proposeDimensions() { return { cols: 80, rows: 24 } } } }))
vi.mock('@xterm/addon-webgl', () => ({ WebglAddon: class { onContextLoss() {} dispose() {} } }))
vi.mock('@xterm/addon-web-links', () => ({ WebLinksAddon: class {} }))

type Sent = { path: string; query: URLSearchParams; method: string; headers: Record<string, string> }
let sent: Sent[] = []
type Route = (request: Sent) => { status?: number; body?: unknown } | undefined

function json(body: unknown, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

/** fetch answers by route (the first that returns an answer), recording every request with its headers. */
function fakeFetch(...routes: Route[]) {
  sent = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = new URL(String(input), 'http://fixture.test')
    const request: Sent = {
      path: url.pathname.replace(/^\/api\/v1\//, ''),
      query: url.searchParams,
      method: (init.method ?? 'GET').toUpperCase(),
      headers: Object.fromEntries(new Headers(init.headers).entries()),
    }
    sent.push(request)
    for (const route of routes) {
      const answer = route(request)
      if (answer) return json(answer.body ?? {}, answer.status ?? 200)
    }
    return json({}, 200)
  }))
}

const KEY = 'x-synth-city-operator-token'
const SESSION = 'x-synth-city-user-session'
/** The request carried the session alone: the session header, and no Director key. */
const sessionOnly = (request: Sent | undefined) => {
  expect(request, 'the request was sent').toBeDefined()
  expect(request!.headers[SESSION]).toBe('sess-1')
  expect(request!.headers[KEY]).toBeUndefined()
}

beforeEach(() => {
  resetRequestTracking()
  clearUserSession()
  clearOperatorToken()
  setOperatorToken('stored-key')
  setUserSession('sess-1')
})
afterEach(() => {
  vi.unstubAllGlobals()
  clearUserSession()
  clearOperatorToken()
})

describe('deferred credential displays', () => {
  beforeEach(() => clearOperatorToken())

  it('opens the external actors list with a session alone', async () => {
    fakeFetch(() => ({ body: [] }))
    render(<MemoryRouter><ExternalActorsPage /></MemoryRouter>)
    await waitFor(() => sessionOnly(sent.find((request) => request.path === 'external/agent-mail/actors')))
  })

  it('opens From Mail with a session without discovering or prompting for a Director key', async () => {
    fakeFetch((request) => request.path === 'agent-mail/authentication-status'
      ? { status: 503 } : { body: { presets: [], members: [], sessions: [], providers: [], projects: [] } })
    render(<MemoryRouter><AgentTeamsPage /></MemoryRouter>)
    fireEvent.click(await screen.findByRole('button', { name: 'From Mail' }))
    expect(await screen.findByRole('dialog', { name: 'Create From Agent Mail' })).toBeInTheDocument()
    expect(sent.some((request) => request.path === 'agent-mail/authentication-status')).toBe(false)
    expect(screen.queryByRole('dialog', { name: 'Director key' })).not.toBeInTheDocument()
  })

  it('reads wake audit with a session and leaves the bound wake controls available', async () => {
    fakeFetch(() => ({ body: { attempts: [] } }))
    const session = { cwd: '/fixture', session_name: 'fixture', mail_member_id: 3, mail_mcp_session_id: 5 }
    render(<SessionCard session={session as never} gridPosition={null} onClick={vi.fn()} onRefresh={vi.fn()} onKill={vi.fn()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Wake details' }))
    await waitFor(() => sessionOnly(sent.find((request) => request.path === 'agent-mail/wake-attempts')))
    expect(screen.queryByText(/Director key required/)).not.toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Enable wake participation for 5' })).toBeEnabled()
  })
})

const copyScope = {
  id: 2, repo_owner: 'fixture', repo_name: 'repository',
  continuation_enabled: false, max_continuation_revisions: 3, max_continuation_failed_heads: 8,
  max_failed_heads_per_revision: 1, max_scope_paths: 4, max_scope_commands: 8,
} as TeamGithubScope

type CopyDialog = 'scope limits' | 'supervisor binding' | 'required checks' | 'delivery policy' | 'recovery policy'

function SettingsCopy({ kind }: { kind: CopyDialog }) {
  const revisions = useDeliveryRevisions()
  const common = { open: true, onOpenChange: vi.fn(), refresh: async () => {}, onReturnFocus: vi.fn() }
  switch (kind) {
    case 'scope limits': return <ScopeLimitsDialog {...common} scope={copyScope} />
    case 'supervisor binding': return <SupervisorBindingDialog {...common} presetId={1} presetName="Fixture team" observation={null} />
    case 'required checks': return <RequiredChecksDialog {...common} scope={copyScope} revisions={revisions} />
    case 'delivery policy': return <DeliveryPolicyDialog {...common} scope={copyScope} revisions={revisions} />
    case 'recovery policy': return <ContinuationPolicyDialog state={{ scope: copyScope }} autonomyEnabled={false}
      onOpenChange={vi.fn()} onSave={async () => {}} />
  }
}

describe('settings key advice', () => {
  it.each([
    { kind: 'scope limits', explanation: 'fixture/repository' },
    { kind: 'supervisor binding', explanation: 'Fixture team' },
    { kind: 'required checks', explanation: 'every check below succeeds on its exact head' },
    { kind: 'delivery policy', explanation: 'These choices apply to the next attempt' },
    { kind: 'recovery policy', explanation: 'These caps bound recovery' },
  ] satisfies { kind: CopyDialog; explanation: string }[])('keeps the $kind explanation and limits key advice to key mode', async ({ kind, explanation }) => {
    fakeFetch(() => ({ body: { definitions: {}, history: [], items: [], events: [], total: 0 } }))
    const signedIn = render(<SettingsCopy kind={kind} />)
    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent(explanation)
    expect(dialog).not.toHaveTextContent(/Director key/)
    signedIn.unmount()

    clearUserSession()
    render(<SettingsCopy kind={kind} />)
    const keyDialog = await screen.findByRole('dialog')
    expect(keyDialog).toHaveTextContent(explanation)
    expect(keyDialog).toHaveTextContent(/Director key/)
  })

  it('keeps audit retry available with session-appropriate advice', () => {
    const onUnlock = vi.fn()
    const panel = <NeedsALookPanel state="locked" groups={[]} names={{}} truncated={false}
      onShowEvents={vi.fn()} onUnlock={onUnlock} />
    const signedIn = render(panel)
    expect(screen.getByText('Refused requests could not be read.')).toBeInTheDocument()
    expect(screen.queryByText(/Director key is needed/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Unlock' }))
    expect(onUnlock).toHaveBeenCalledOnce()
    signedIn.unmount()

    clearUserSession()
    render(panel)
    expect(screen.getByText('The Director key is needed to read refused requests.')).toBeInTheDocument()
  })
})

describe('group 2: lib/api.ts merges a caller header over the tab header whatever its letter case', () => {
  beforeEach(() => {
    clearUserSession()
  })

  it('a Headers instance carrying the key, with a key stored, sends one key value: the caller one', async () => {
    fakeFetch()
    await apiClient('agent-teams/presets', { headers: new Headers({ 'X-Synth-City-Operator-Token': 'caller-key' }) })
    expect(sent).toHaveLength(1)
    expect(sent[0].headers[KEY]).toBe('caller-key')
  })

  it('a plain header object in another letter case does the same', async () => {
    fakeFetch()
    await apiClient('agent-teams/presets', { headers: { 'x-SYNTH-city-operator-TOKEN': 'caller-key' } })
    expect(sent[0].headers[KEY]).toBe('caller-key')
  })
})

describe('group 3: session first where a page or API function reads the credential itself', () => {
  it('agent-mail directorReadHeaders (the team read)', async () => {
    fakeFetch(() => ({ body: { members: [] } }))
    await fetchAgentMailTeam(false)
    sessionOnly(sent.find((request) => request.path === 'agent-mail/team'))
    expect(getOperatorToken()).toBe('stored-key')
  })

  it('queueAgentMailInboxCheck', async () => {
    fakeFetch(() => ({ body: { ok: true, target: 't', prompt: 'p' } }))
    await queueAgentMailInboxCheck(4)
    sessionOnly(sent.find((request) => request.path === 'agent-mail/members/4/queue-inbox-check'))
  })

  it('fetchMailWakeAttempts and updateMailWakeParticipation', async () => {
    fakeFetch(() => ({ body: { attempts: [] } }))
    await fetchMailWakeAttempts(3)
    await updateMailWakeParticipation(5, true, 'back on')
    sessionOnly(sent.find((request) => request.path === 'agent-mail/wake-attempts'))
    sessionOnly(sent.find((request) => request.path === 'agent-mail/sessions/5/wake-participation'))
  })

  it("fetchTerminalToken's interactive ticket, when the caller gives no credential", async () => {
    fakeFetch(() => ({ body: { token: 'ticket' } }))
    await fetchTerminalToken('deck:1', 'interactive')
    sessionOnly(sent.find((request) => request.path === 'agent-bridge/token'))
  })

  it('pasteBridgeAttachment sends its ticket with the session, never the key', async () => {
    fakeFetch(() => ({ body: { token: 'attachment-ticket' } }))
    await pasteBridgeAttachment('deck:1', 9, { submit: false })
    const paste = sent.find((request) => request.path.endsWith('/attachments/9/paste'))
    sessionOnly(paste)
    expect(paste!.headers['x-synth-city-terminal-token']).toBe('attachment-ticket')
  })

  it("useTerminal.setReadOnly maps the view's key through credentialFor", async () => {
    fakeFetch(() => ({ body: { token: 'ticket' } }))
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
    vi.stubGlobal('WebSocket', class {
      binaryType = 'blob'
      addEventListener() {}
      close() {}
      send() {}
    })
    const container = document.createElement('div')
    document.body.appendChild(container)
    const { result } = renderHook(() => useTerminal({ current: container }, { current: container }, null, { target: 'deck:1' }))
    await act(async () => { await result.current.setReadOnly(false, 'typed-key') })
    sessionOnly(sent.find((request) => request.path === 'agent-bridge/token' && request.query.get('purpose') === 'interactive'))
    container.remove()
  })

  it("KillSessionDialog sends the kill with the session, though the dialog holds the key", async () => {
    fakeFetch(() => ({ body: { success: true } }))
    const onKilled = vi.fn()
    render(<KillSessionDialog open onOpenChange={vi.fn()} session={{ session_name: 'deck:1' } as never}
      isWorktreeSession={false} onKilled={onKilled} />)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Kill' })) })
    await waitFor(() => expect(onKilled).toHaveBeenCalled())
    sessionOnly(sent.find((request) => request.method === 'DELETE' && request.path === 'agent-bridge/sessions/deck%3A1'))
    expect(getOperatorToken()).toBe('stored-key')
  })
})

/** A work item whose retry is eligible, for the protected recovery panel. */
const work = { item: { id: 7, issue_number: 12 }, actions: [{ name: 'retry', state: 'eligible', required_actor: 'director', reason: 'ok' }] }

async function confirmRetry() {
  render(<ProtectedRemedies work={work as never} refresh={vi.fn(async () => undefined)} />)
  fireEvent.click(screen.getByRole('button', { name: 'Retry issue' }))
  await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Confirm retry' })) })
}

describe('ProtectedRemedies', () => {
  it('group 3: the retry goes with the session, though the page reads the stored key', async () => {
    fakeFetch(() => ({ body: { id: 7, dispatch_status: 'pending', status_note: null } }))
    await confirmRetry()
    await waitFor(() => expect(sent.some((request) => request.path.endsWith('/retry'))).toBe(true))
    sessionOnly(sent.find((request) => request.path === 'agent-teams/github-work-items/7/retry'))
  })

  it('group 1: a refused session keeps the stored key and opens no key entry', async () => {
    fakeFetch(() => ({ status: 401, body: { detail: 'not_team_director' } }))
    await confirmRetry()
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    expect(getOperatorToken()).toBe('stored-key')
    expect(screen.queryByLabelText(/Director key/)).toBeNull()
  })
})

describe('group 1: campaign directorFailure', () => {
  const refused = new ApiHttpError('refused', 401)

  it('a refused session keeps the key, and says so', () => {
    const clearStoredToken = vi.fn()
    const message = directorFailure(refused, {
      write: true, action: 'Finish', retry: 'finishing', clearStoredToken, onRefresh: vi.fn(),
      credential: { kind: 'session', token: 'sess-1' },
    })
    expect(clearStoredToken).not.toHaveBeenCalled()
    expect(message).toBe('Your sign-in session was refused. Sign in again.')
  })

  it('a refused key is cleared, as before sign-in existed', () => {
    const clearStoredToken = vi.fn()
    const message = directorFailure(refused, {
      write: true, action: 'Finish', retry: 'finishing', clearStoredToken, onRefresh: vi.fn(),
      credential: { kind: 'key', token: 'stored-key' },
    })
    expect(clearStoredToken).toHaveBeenCalledTimes(1)
    expect(message).toBe('The Director key was rejected.')
  })
})

describe('group 1: the audit page keeps the key when the session is refused', () => {
  const metrics = {
    window_start: '2026-10-01T00:00:00Z', window_end: '2026-10-30T00:00:00Z', filter_scope: 'all',
    counting_unit_note: 'note', available_interval_start: '2026-10-01T00:00:00Z',
    available_interval_end: '2026-10-30T00:00:00Z', missing_intervals: [], instrumentation_start: '2026-09-01T00:00:00Z',
    metrics: [],
  }
  const empty = { items: [], total: 0, page: 1, page_size: 25, snapshot_labels: [] }
  /** The audit reads, with the events read or the refusals read refused. */
  const auditRoutes = (refuse: 'events' | 'refusals'): Route => (request) => {
    if (request.path === 'factory/metrics') return { body: metrics }
    if (request.path === 'factory/context-keys') return { body: { teams: [], repositories: [] } }
    if (request.path === 'agent-teams/presets') return { body: { presets: [] } }
    if (request.path === 'agent-mail/team') return { body: { members: [] } }
    if (request.path === 'factory/audit-events') {
      const isRefusals = request.query.get('event_kind') === 'continuation_request'
      if ((refuse === 'refusals') === isRefusals) return { status: 401, body: { detail: 'not_team_director' } }
      return { body: empty }
    }
    return undefined
  }

  it('loads protected audit events with a session alone', async () => {
    clearOperatorToken()
    fakeFetch(auditRoutes('refusals'))
    render(<AuditMetricsPage />)
    await waitFor(() => sessionOnly(sent.find((request) => request.path === 'factory/audit-events'
      && request.query.get('event_kind') !== 'continuation_request')))
    expect(screen.queryByRole('dialog', { name: 'Director key' })).not.toBeInTheDocument()
  })

  // The session token equals the stored key here, so only the credential kind tells the refused session from the key:
  // a check on the token value alone would clear the key.
  it.each(['events', 'refusals'] as const)('the %s read, refused for the session, keeps the stored key', async (refuse) => {
    clearOperatorToken()
    clearUserSession()
    setOperatorToken('same-value')
    setUserSession('same-value')
    fakeFetch(auditRoutes(refuse))
    render(<AuditMetricsPage />)
    await waitFor(() => expect(sent.some((request) => request.path === 'factory/audit-events'
      && (request.query.get('event_kind') === 'continuation_request') === (refuse === 'refusals'))).toBe(true))
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
    const audit = sent.filter((request) => request.path === 'factory/audit-events')
    for (const request of audit) {
      expect(request.headers[SESSION]).toBe('same-value')
      expect(request.headers[KEY]).toBeUndefined()
    }
    expect(getOperatorToken()).toBe('same-value')
  })
})

// #2089 (V1 review 1019): the stored key is stored or cleared only on an outcome of the key itself. A refused session or
// a refused terminal ticket never clears it, and a typed key is stored only after a request that sent it.
describe('keyWasRefused: only the key, sent, and refused as the key', () => {
  const refusal = (status: number, detail?: string) => new ApiHttpError('refused', status, undefined, undefined, undefined, detail)
  const key = { kind: 'key', token: 'k' } as const
  const session = { kind: 'session', token: 's' } as const

  it('is true only for a sent key answered 401 operator_token_invalid', () => {
    expect(keyWasRefused(refusal(401, 'operator_token_invalid'), key)).toBe(true)
    expect(keyWasRefused(refusal(401, 'operator_token_invalid'), session)).toBe(false)
    expect(keyWasRefused(refusal(401, 'operator_token_invalid'), null)).toBe(false)
    expect(keyWasRefused(refusal(401, 'user_session_invalid'), key)).toBe(false)
    expect(keyWasRefused(refusal(401, 'Invalid or expired token'), key)).toBe(false)
    expect(keyWasRefused(refusal(403, 'operator_token_invalid'), key)).toBe(false)
    expect(keyWasRefused(new Error('operator_token_invalid'), key)).toBe(false)
  })
})

describe('KillSessionDialog keeps the key on outcomes that are not the key own', () => {
  function renderKill() {
    const onKilled = vi.fn()
    render(<KillSessionDialog open onOpenChange={vi.fn()} session={{ session_name: 'deck:1' } as never}
      isWorktreeSession={false} onKilled={onKilled} />)
    return onKilled
  }

  it('a refused session keeps the stored key and says the session was refused', async () => {
    fakeFetch(() => ({ status: 401, body: { detail: 'user_session_invalid' } }))
    renderKill()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Kill' })) })
    expect(await screen.findByText('Your sign-in session was refused. Sign in again.')).toBeInTheDocument()
    expect(getOperatorToken()).toBe('stored-key')
  })

  it('kills with a session alone and leaves the Director key prompt closed', async () => {
    clearOperatorToken()
    fakeFetch(() => ({ body: { success: true } }))
    const onKilled = renderKill()
    expect(screen.queryByLabelText('Director key')).not.toBeInTheDocument()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Kill' })) })
    await waitFor(() => expect(onKilled).toHaveBeenCalled())
    sessionOnly(sent.find((request) => request.method === 'DELETE'))
    expect(getOperatorToken()).toBeNull()
  })

  it('with no session, a refused key is cleared as before', async () => {
    clearUserSession()
    fakeFetch(() => ({ status: 401, body: { detail: 'operator_token_invalid' } }))
    renderKill()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Kill' })) })
    expect(await screen.findByText(/Director key was rejected/)).toBeInTheDocument()
    expect(getOperatorToken()).toBeNull()
  })
})

describe('ProtectedRemedies with a session as the only credential', () => {
  it('retries with a session alone after confirmation and opens no key prompt', async () => {
    clearOperatorToken()
    fakeFetch(() => ({ body: { id: 7, dispatch_status: 'pending', status_note: null } }))
    await confirmRetry()
    expect(screen.queryByLabelText('Director key')).not.toBeInTheDocument()
    await waitFor(() => expect(sent.some((request) => request.path.endsWith('/retry'))).toBe(true))
    sessionOnly(sent.find((request) => request.path === 'agent-teams/github-work-items/7/retry'))
    expect(getOperatorToken()).toBeNull()
  })
})

describe('ProtectedRemedies keeps a typed key in memory until a retry sent with it succeeds (V1 review 1023)', () => {
  const retries = () => sent.filter((request) => request.path === 'agent-teams/github-work-items/7/retry')
  async function typeKey(value: string) {
    fireEvent.change(await screen.findByLabelText('Director key'), { target: { value } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Authorize retry' })) })
  }
  beforeEach(() => {
    clearUserSession()
    clearOperatorToken()
  })

  it('stores the typed key after the retry sent with it succeeds', async () => {
    fakeFetch(() => ({ body: { id: 7, dispatch_status: 'pending', status_note: null } }))
    await confirmRetry()
    await typeKey('typed-key')
    await waitFor(() => expect(retries()).toHaveLength(1))
    expect(retries()[0].headers[KEY]).toBe('typed-key')
    await waitFor(() => expect(getOperatorToken()).toBe('typed-key'))
  })

  it.each([
    ['a server error', 500, 'boom'],
    ['a refused key', 401, 'operator_token_invalid'],
  ])('does not store the typed key after %s', async (_name, status, detail) => {
    fakeFetch(() => ({ status, body: { detail } }))
    await confirmRetry()
    await typeKey('typed-key')
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    expect(retries()).toHaveLength(1)
    expect(getOperatorToken()).toBeNull()
  })

  it('keeps no key after a failed retry is closed: the next retry asks for a key again', async () => {
    fakeFetch(() => ({ status: 500, body: { detail: 'boom' } }))
    await confirmRetry()
    await typeKey('typed-key')
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    // The failed attempt leaves the key entry open; closing it leaves no key in this tab.
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(getOperatorToken()).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Retry issue' }))
    await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Confirm retry' })) })
    expect(await screen.findByLabelText('Director key')).toBeInTheDocument()
    expect(retries()).toHaveLength(1)
  })

  it('drops a key typed after a refusal when the re-confirmed retry with it fails', async () => {
    let calls = 0
    fakeFetch((request) => request.path.endsWith('/retry')
      ? (calls++ === 0 ? { status: 401, body: { detail: 'operator_token_invalid' } } : { status: 500, body: { detail: 'boom' } })
      : undefined)
    await confirmRetry()
    await typeKey('first-key')
    await typeKey('second-key')
    await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Confirm retry' })) })
    await waitFor(() => expect(retries()).toHaveLength(2))
    expect(retries()[1].headers[KEY]).toBe('second-key')
    expect(getOperatorToken()).toBeNull()
    // The failed key is not reused: the next retry asks for a key, and sends nothing until one is given.
    fireEvent.click(screen.getByRole('button', { name: 'Retry issue' }))
    await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Confirm retry' })) })
    expect(await screen.findByLabelText('Director key')).toBeInTheDocument()
    expect(retries()).toHaveLength(2)
  })

  it('a cancelled re-confirmation stores nothing; the next confirmed retry sends the replacement and stores it on success', async () => {
    let calls = 0
    fakeFetch((request) => request.path.endsWith('/retry')
      ? (calls++ === 0 ? { status: 401, body: { detail: 'operator_token_invalid' } } : { body: { id: 7, dispatch_status: 'pending', status_note: null } })
      : undefined)
    await confirmRetry()
    await typeKey('first-key')
    expect(retries()).toHaveLength(1)
    // The refusal consumed the confirmation, so the replacement waits for a new one, which is cancelled.
    await typeKey('second-key')
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
    expect(getOperatorToken()).toBeNull()
    expect(retries()).toHaveLength(1)
    // A fresh confirmation sends the replacement with no new prompt; only its success stores it.
    fireEvent.click(screen.getByRole('button', { name: 'Retry issue' }))
    await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Confirm retry' })) })
    await waitFor(() => expect(retries()).toHaveLength(2))
    expect(retries()[1].headers[KEY]).toBe('second-key')
    expect(screen.queryByLabelText('Director key')).toBeNull()
    await waitFor(() => expect(getOperatorToken()).toBe('second-key'))
  })

  it('a key held after a cancel does not follow the page to another work item', async () => {
    fakeFetch(() => ({ status: 401, body: { detail: 'operator_token_invalid' } }))
    const refresh = vi.fn(async () => undefined)
    const other = { ...work, item: { id: 8, issue_number: 13 } }
    // Mounted the way WorkDetailPage mounts it: keyed by the work item.
    const { rerender } = render(<ProtectedRemedies key={7} work={work as never} refresh={refresh} />)
    fireEvent.click(screen.getByRole('button', { name: 'Retry issue' }))
    await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Confirm retry' })) })
    await typeKey('first-key')
    await typeKey('second-key')
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
    rerender(<ProtectedRemedies key={8} work={other as never} refresh={refresh} />)
    fireEvent.click(screen.getByRole('button', { name: 'Retry issue' }))
    await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Confirm retry' })) })
    expect(await screen.findByLabelText('Director key')).toBeInTheDocument()
    expect(sent.filter((request) => request.path.endsWith('/retry'))).toHaveLength(1)
    expect(getOperatorToken()).toBeNull()
  })
})

describe('attachment paste keeps the server reason at the HTTP boundary (V1 review 1023)', () => {
  const pasteRefused = (detail: string) => fakeFetch((request) =>
    request.path.endsWith('/attachments/9/paste') ? { status: 401, body: { detail } } : { body: { token: 'attachment-ticket' } })
  const failure = () => pasteBridgeAttachment('deck:1', 9, { submit: false }).then(() => null, (error: unknown) => error)

  it('a refused key reaches keyWasRefused as the key refusal', async () => {
    clearUserSession()
    pasteRefused('operator_token_invalid')
    const error = await failure()
    expect(error).toBeInstanceOf(ApiHttpError)
    expect((error as ApiHttpError).detailCode).toBe('operator_token_invalid')
    expect(keyWasRefused(error, { kind: 'key', token: 'stored-key' })).toBe(true)
  })

  it('a refused ticket keeps its own reason and is not the key refusal', async () => {
    clearUserSession()
    pasteRefused('Invalid or expired token')
    const error = await failure()
    expect((error as ApiHttpError).detailCode).toBe('Invalid or expired token')
    expect(keyWasRefused(error, { kind: 'key', token: 'stored-key' })).toBe(false)
  })

  it('a refused session keeps its own reason and is not the key refusal', async () => {
    pasteRefused('user_session_invalid')
    const error = await failure()
    expect((error as ApiHttpError).detailCode).toBe('user_session_invalid')
    expect(keyWasRefused(error, { kind: 'session', token: 'sess-1' })).toBe(false)
  })
})

describe('paste carries its ticket and one Director credential', () => {
  it('with no session: the ticket and the key, never a session', async () => {
    clearUserSession()
    fakeFetch(() => ({ body: { token: 'attachment-ticket' } }))
    await pasteBridgeAttachment('deck:1', 9, { submit: false })
    const paste = sent.find((request) => request.path.endsWith('/attachments/9/paste'))
    expect(paste!.headers['x-synth-city-terminal-token']).toBe('attachment-ticket')
    expect(paste!.headers[KEY]).toBe('stored-key')
    expect(paste!.headers[SESSION]).toBeUndefined()
  })
})
