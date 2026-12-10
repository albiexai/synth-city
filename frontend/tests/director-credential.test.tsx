import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { deleteAgentTeamPreset } from '../src/features/agent-teams/api'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { useOperatorTokenFlow } from '../src/features/agent-teams/useOperatorTokenFlow'
import { ApiHttpError, CredentialConflictError, resetRequestTracking, setSigninEnabled } from '../src/lib/api'
import {
  clearUserSession, credentialFor, credentialHeaders, type DirectorCredential, setUserSession, storedCredential,
} from '../src/lib/authHeaders'

// #2089 (S3-b1a, step 3 plan R1): one Director credential type. A Director action runs with the session when one is
// stored, with no key prompt; otherwise with the stored key or the key the prompt asks for, exactly as before sign-in.
// A request never carries both. The backend is faked at fetch; nothing here reaches a network.

type Sent = { path: string; method: string; headers: Record<string, string> }
let sent: Sent[] = []

/** fetch answers each call with the next status in `statuses` (the last one repeats), recording what was sent. */
function fakeFetch(statuses: number[] = [204], detail = 'operator_token_invalid') {
  sent = []
  let call = 0
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    sent.push({
      path: String(url).replace(/^\/api\/v1\//, ''),
      method: (init.method ?? 'GET').toUpperCase(),
      headers: Object.fromEntries(new Headers(init.headers).entries()),
    })
    const status = statuses[Math.min(call++, statuses.length - 1)]
    return status === 204
      ? new Response(null, { status })
      : new Response(JSON.stringify(status >= 400 ? { detail } : {}), { status, headers: { 'Content-Type': 'application/json' } })
  }))
}

/** A Director action through the shared key flow: it deletes team 1 with the credential it is given. */
function DeleteTeam({ onResult }: { onResult: (outcome: { credential?: DirectorCredential; error?: unknown }) => void }) {
  const { withOperatorToken, tokenDialog } = useOperatorTokenFlow('to test the Director credential')
  const run = () => {
    let used: DirectorCredential | undefined
    void withOperatorToken(async (credential) => {
      used = credential
      return deleteAgentTeamPreset(1, credential)
    }).then(() => onResult({ credential: used }), (error: unknown) => onResult({ credential: used, error }))
  }
  return <><button type="button" onClick={run}>Delete team</button>{tokenDialog}</>
}

const keyHeader = 'x-synth-city-operator-token'
const sessionHeader = 'x-synth-city-user-session'

beforeEach(() => {
  resetRequestTracking()
  setSigninEnabled(null)
  clearUserSession()
  clearOperatorToken()
})
afterEach(() => {
  vi.unstubAllGlobals()
  clearUserSession()
  clearOperatorToken()
})

describe('the one Director credential type', () => {
  it('sends exactly one header for each kind of credential', () => {
    expect(credentialHeaders({ kind: 'key', token: 'k-1' })).toEqual({ 'X-Synth-City-Operator-Token': 'k-1' })
    expect(credentialHeaders({ kind: 'session', token: 's-1' })).toEqual({ 'X-Synth-City-User-Session': 's-1' })
  })

  it('takes the stored session first, then the stored key, else none', () => {
    expect(storedCredential()).toBeNull()
    setOperatorToken('stored-key')
    expect(storedCredential()).toEqual({ kind: 'key', token: 'stored-key' })
    setUserSession('sess-1')
    expect(storedCredential()).toEqual({ kind: 'session', token: 'sess-1' })
    // A key a page holds of its own goes as the session too while one is stored.
    expect(credentialFor('typed-key')).toEqual({ kind: 'session', token: 'sess-1' })
    clearUserSession()
    expect(credentialFor('typed-key')).toEqual({ kind: 'key', token: 'typed-key' })
  })
})

describe('a Director action through the key flow', () => {
  it('test_session_wins_and_never_both_headers: with a session and a stored key, no prompt and only the session', async () => {
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    fakeFetch([204])
    const outcomes: { credential?: DirectorCredential; error?: unknown }[] = []
    render(<DeleteTeam onResult={(outcome) => outcomes.push(outcome)} />)
    fireEvent.click(screen.getByRole('button', { name: 'Delete team' }))
    await waitFor(() => expect(outcomes).toHaveLength(1))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(outcomes[0]).toEqual({ credential: { kind: 'session', token: 'sess-1' } })
    expect(sent.map(({ method, path }) => `${method} ${path}`)).toEqual(['DELETE agent-teams/presets/1'])
    for (const request of sent) {
      expect(request.headers[sessionHeader]).toBe('sess-1')
      expect(request.headers[keyHeader]).toBeUndefined()
    }
  })

  it('test_signin_off_prompts_for_key_as_today: with neither, the key prompt opens and only the key is sent', async () => {
    fakeFetch([204])
    const outcomes: { credential?: DirectorCredential; error?: unknown }[] = []
    render(<DeleteTeam onResult={(outcome) => outcomes.push(outcome)} />)
    fireEvent.click(screen.getByRole('button', { name: 'Delete team' }))
    const dialog = await screen.findByRole('dialog')
    expect(sent).toEqual([])
    fireEvent.change(within(dialog).getByLabelText(/Director key/, { selector: 'input' }), { target: { value: 'typed-key' } })
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Use key' })) })
    await waitFor(() => expect(outcomes).toHaveLength(1))
    expect(outcomes[0]).toEqual({ credential: { kind: 'key', token: 'typed-key' } })
    expect(getOperatorToken()).toBe('typed-key')
    expect(sent).toHaveLength(1)
    expect(sent[0].headers[keyHeader]).toBe('typed-key')
    expect(sent[0].headers[sessionHeader]).toBeUndefined()
  })

  it('a refused session keeps the stored key, opens no key prompt and rethrows', async () => {
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    fakeFetch([401], 'user_session_invalid')
    const outcomes: { credential?: DirectorCredential; error?: unknown }[] = []
    render(<DeleteTeam onResult={(outcome) => outcomes.push(outcome)} />)
    fireEvent.click(screen.getByRole('button', { name: 'Delete team' }))
    await waitFor(() => expect(outcomes).toHaveLength(1))
    expect(outcomes[0].error).toBeInstanceOf(ApiHttpError)
    expect((outcomes[0].error as ApiHttpError).status).toBe(401)
    expect(getOperatorToken()).toBe('stored-key')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(sent).toHaveLength(1)
    expect(sent[0].headers[keyHeader]).toBeUndefined()
  })

  it('a refused key is cleared and asked for again once, as before sign-in existed', async () => {
    setOperatorToken('old-key')
    fakeFetch([401, 204])
    const outcomes: { credential?: DirectorCredential; error?: unknown }[] = []
    render(<DeleteTeam onResult={(outcome) => outcomes.push(outcome)} />)
    fireEvent.click(screen.getByRole('button', { name: 'Delete team' }))
    const dialog = await screen.findByRole('dialog')
    expect(getOperatorToken()).toBeNull()
    fireEvent.change(within(dialog).getByLabelText(/Director key/, { selector: 'input' }), { target: { value: 'new-key' } })
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Use key' })) })
    await waitFor(() => expect(outcomes).toHaveLength(1))
    expect(outcomes[0]).toEqual({ credential: { kind: 'key', token: 'new-key' } })
    expect(sent.map((request) => request.headers[keyHeader])).toEqual(['old-key', 'new-key'])
  })
})

describe('a request that would carry both credentials', () => {
  it('is refused with CredentialConflictError and never reaches the network', async () => {
    setUserSession('sess-1')
    fakeFetch([204])
    // A key credential a page got before sign-in, used after it.
    await expect(deleteAgentTeamPreset(1, { kind: 'key', token: 'earlier-key' })).rejects.toBeInstanceOf(CredentialConflictError)
    expect(sent).toEqual([])
    // The same action with the session credential goes out with the session alone.
    await deleteAgentTeamPreset(1, { kind: 'session', token: 'sess-1' })
    expect(sent).toHaveLength(1)
    expect(sent[0].headers[sessionHeader]).toBe('sess-1')
    expect(sent[0].headers[keyHeader]).toBeUndefined()
  })
})
