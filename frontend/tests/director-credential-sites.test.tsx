import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fetchAgentMailTeam, queueAgentMailInboxCheck } from '../src/features/agent-mail/api'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { fetchMailWakeAttempts, fetchTerminalToken, pasteBridgeAttachment, updateMailWakeParticipation } from '../src/features/cc-bridge/api'
import { KillSessionDialog } from '../src/features/cc-bridge/KillSessionDialog'
import { useTerminal } from '../src/features/cc-bridge/useTerminal'
import { AuditMetricsPage } from '../src/features/factory/AuditMetricsPanel'
import { directorFailure } from '../src/features/factory/components/campaign/CampaignFinish'
import { ProtectedRemedies } from '../src/features/factory/components/ProtectedRemedies'
import { ApiHttpError, apiClient, keyWasRefused, resetRequestTracking, setSigninEnabled } from '../src/lib/api'
import { clearUserSession, setUserSession } from '../src/lib/authHeaders'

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
  setSigninEnabled(null)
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

describe('group 2: lib/api.ts merges a caller header over the tab header whatever its letter case', () => {
  beforeEach(() => {
    clearUserSession()
    setSigninEnabled(true)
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

  it('a typed key is not stored when the kill went with the session', async () => {
    clearOperatorToken()
    fakeFetch(() => ({ body: { success: true } }))
    const onKilled = renderKill()
    fireEvent.change(screen.getByLabelText('Director key'), { target: { value: 'typed-key' } })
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

describe('ProtectedRemedies stores a typed key only when the retry sends it', () => {
  it('with a session, the typed key is not stored and the retry goes with the session', async () => {
    clearOperatorToken()
    fakeFetch(() => ({ body: { id: 7, dispatch_status: 'pending', status_note: null } }))
    await confirmRetry()
    fireEvent.change(await screen.findByLabelText('Director key'), { target: { value: 'typed-key' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Authorize retry' })) })
    await waitFor(() => expect(sent.some((request) => request.path.endsWith('/retry'))).toBe(true))
    sessionOnly(sent.find((request) => request.path === 'agent-teams/github-work-items/7/retry'))
    expect(getOperatorToken()).toBeNull()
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
