import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AllAvailablePlugins } from '../src/features/plugins/AllAvailablePlugins'
import { MarketplaceBrowser } from '../src/features/plugins/MarketplaceBrowser'
import { MarketplaceManager } from '../src/features/plugins/MarketplaceManager'
import { PluginInstallWizard } from '../src/features/plugins/PluginInstallWizard'
import { actorFetch, resetActorToken } from '../src/features/agent-mail/actorAuth'
import { pasteBridgeAttachment, uploadBridgeAttachment } from '../src/features/cc-bridge/api'
import { ExportCard } from '../src/features/usage/ExportCard'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { apiDownload, apiFetch, clearUserSession, resetRequestTracking, setUserSession } from '../src/lib/api'

// #2202 (S2-d2): every API caller that made its own request now goes through the shared credential path, so with
// sign-in on each carries the session (or the chosen key). Three callers keep a credential of their own and never get
// the session: the external-actor Bearer, the terminal attachment ticket and the terminal WebSocket ticket.

type Call = { path: string; method: string; mode?: RequestMode; headers: Record<string, string> }
type Answer = { status?: number; body?: unknown; headers?: Record<string, string> } | Promise<never>
let calls: Call[] = []

function fakeBackend(answer: (call: Call) => Answer = () => ({ body: {} })) {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const call = { path: String(url).replace(/^\/api\/v1\//, '').split('?')[0], method: (init.method ?? 'GET').toUpperCase(), mode: init.mode,
      headers: Object.fromEntries(new Headers(init.headers).entries()) }
    calls.push(call)
    const result = answer(call)
    if (result instanceof Promise) return result
    const { status = 200, body = {}, headers = { 'Content-Type': 'application/json' } } = result
    return new Response(status === 204 ? null : body instanceof Blob ? body : JSON.stringify(body), { status, headers })
  }))
}

const SESSION = 'x-synth-city-user-session'
const KEY = 'x-synth-city-operator-token'
const credentialsOf = (call: Call) => ['x-synth-city-user-session', 'x-synth-city-operator-token', 'authorization', 'x-synth-city-terminal-token']
  .filter((name) => name in call.headers)

const MARKETPLACE = { name: 'm1', repo: 'acme/m1', install_location: '/tmp/m1', plugin_count: 1, auto_update: false }
const PLUGIN = { name: 'p1', description: 'A plugin', version: '1.0.0', install_command: '/plugin install p1@m1' }
const noop = () => {}

// Each migrated caller, triggered the way a person does on its page. `path` and `method` name the request it makes.
const CALLERS: { name: string; path: string; method: string; run: () => Promise<void> }[] = [
  { name: 'all available plugins', path: 'plugins/available', method: 'GET', run: async () => {
    render(<AllAvailablePlugins installedPlugins={[]} onInstall={noop} onViewDetails={noop} searchQuery="" onSearchChange={noop} />)
  } },
  { name: 'marketplace browse', path: 'plugins/marketplace/m1/browse', method: 'GET', run: async () => {
    render(<MarketplaceBrowser marketplaces={[MARKETPLACE]} installedPlugins={[]} onInstall={noop} onUninstall={noop} />)
  } },
  { name: 'marketplace plugin preview', path: 'plugins/marketplace/m1/plugin/p1', method: 'GET', run: async () => {
    render(<MarketplaceBrowser marketplaces={[MARKETPLACE]} installedPlugins={[]} onInstall={noop} onUninstall={noop} />)
    await userEvent.click(await screen.findByText('p1'))
  } },
  { name: 'add marketplace', path: 'plugins/marketplaces', method: 'POST', run: async () => {
    render(<MarketplaceManager marketplaces={[MARKETPLACE]} onRefresh={noop} />)
    await userEvent.click(screen.getByRole('button', { name: /Add Marketplace/ }))
    await userEvent.type(screen.getByLabelText('Marketplace'), 'acme/m2')
    await userEvent.click(screen.getByRole('button', { name: /^Add$|Add marketplace$/i }))
  } },
  { name: 'remove marketplace', path: 'plugins/marketplaces/m1', method: 'DELETE', run: async () => {
    vi.stubGlobal('confirm', () => true)
    render(<MarketplaceManager marketplaces={[MARKETPLACE]} onRefresh={noop} />)
    await userEvent.click(screen.getByTitle('Remove marketplace'))
  } },
  { name: 'update marketplace', path: 'plugins/marketplace/m1/update', method: 'POST', run: async () => {
    render(<MarketplaceManager marketplaces={[MARKETPLACE]} onRefresh={noop} />)
    await userEvent.click(screen.getByTitle('Update marketplace'))
  } },
  { name: 'marketplace auto-update', path: 'plugins/marketplace/m1/auto-update', method: 'PUT', run: async () => {
    render(<MarketplaceManager marketplaces={[MARKETPLACE]} onRefresh={noop} />)
    await userEvent.click(screen.getByRole('switch'))
  } },
  { name: 'install plugin', path: 'plugins/install', method: 'POST', run: async () => {
    render(<PluginInstallWizard plugin={PLUGIN} marketplaceName="m1" open onOpenChange={noop} onComplete={noop} />)
    await userEvent.click(screen.getByRole('button', { name: /Install Plugin/ }))
  } },
  { name: 'Agent Mail actor provision', path: 'external/agent-mail/actors', method: 'POST', run: async () => {
    await actorFetch('external/agent-mail/inbox').catch(() => undefined)
  } },
  { name: 'usage export', path: 'usage/export', method: 'GET', run: async () => {
    render(<ExportCard projectPath={null} />)
    await userEvent.click(screen.getByRole('button', { name: /Download/ }))
  } },
  { name: 'backup download', path: 'backup/7/download', method: 'GET', run: async () => {
    await apiDownload('backup/7/download', 'nightly.zip').catch(() => undefined)
  } },
]

const answers = (call: Call): Answer => {
  if (call.path === 'external/agent-mail/actors') return { body: { token: 'actor-token' } }
  if (call.path === 'usage/export') return { body: new Blob(['date,cost']), headers: { 'Content-Disposition': 'attachment; filename="usage-daily-2026-12-10.csv"' } }
  if (call.path === 'backup/7/download') return { body: new Blob(['zip']), headers: { 'Content-Disposition': 'attachment; filename="nightly-2026.zip"' } }
  if (call.path === 'plugins/marketplace/m1/browse') return { body: { plugins: [PLUGIN] } }
  if (call.path === 'plugins/available') return { body: { plugins: [] } }
  return { body: { name: 'm2', success: true, message: 'ok' } }
}

beforeEach(() => {
  resetRequestTracking()
  vi.stubGlobal('URL', Object.assign(Object.create(URL), URL, { createObjectURL: vi.fn(() => 'blob:fake'), revokeObjectURL: vi.fn() }))
  resetActorToken()
})
afterEach(() => { vi.unstubAllGlobals(); clearUserSession(); clearOperatorToken() })

const callTo = async (caller: (typeof CALLERS)[number]) => {
  await waitFor(() => expect(calls.some((call) => call.path === caller.path && call.method === caller.method)).toBe(true))
  return calls.find((call) => call.path === caller.path && call.method === caller.method)!
}

describe('every migrated caller carries the one credential the tab has (#2202)', () => {
  it.each(CALLERS)('$name: a stored session, and no key', async (caller) => {
    setOperatorToken('stale-key')
    setUserSession('sess-1')
    fakeBackend(answers)
    await caller.run()
    const call = await callTo(caller)
    expect(call.headers[SESSION]).toBe('sess-1')
    expect(credentialsOf(call)).toEqual([SESSION])
  })

  it.each(CALLERS)('$name: the emergency key alone, with sign-in on', async (caller) => {
    setOperatorToken('chosen-key')
    fakeBackend(answers)
    await caller.run()
    const call = await callTo(caller)
    expect(call.headers[KEY]).toBe('chosen-key')
    expect(credentialsOf(call)).toEqual([KEY])
  })

  it.each(CALLERS)('$name: with sign-in off and nothing stored, no credential at all (as before)', async (caller) => {
    fakeBackend(answers)
    await caller.run()
    expect(credentialsOf(await callTo(caller))).toEqual([])
  })
})

describe('the credential exceptions keep their own credential and never get the session (#2202)', () => {
  it('Agent Mail actor reads carry the actor Bearer only', async () => {
    setUserSession('sess-1')
    fakeBackend(answers)
    await actorFetch('external/agent-mail/inbox').catch(() => undefined)
    const read = calls.find((call) => call.path === 'external/agent-mail/inbox')!
    expect(read.headers.authorization).toBe('Bearer actor-token')
    expect(credentialsOf(read)).toEqual(['authorization'])
  })

  it('a terminal attachment carries its ticket only', async () => {
    setUserSession('sess-1')
    fakeBackend((call) => call.path === 'agent-bridge/token' ? { body: { token: 'ticket-1', expires_in: 60 } } : { body: { id: 1 } })
    await uploadBridgeAttachment('team:1.0', new File(['x'], 'x.png', { type: 'image/png' }))
    const upload = calls.find((call) => call.path.endsWith('/attachments'))!
    expect(upload.headers['x-synth-city-terminal-token']).toBe('ticket-1')
    expect(credentialsOf(upload)).toEqual(['x-synth-city-terminal-token'])
    // The ticket itself is asked for with the person's own credential.
    expect(calls.find((call) => call.path === 'agent-bridge/token')!.headers[SESSION]).toBe('sess-1')
  })

  it('an attachment paste adds the stored key, and may be redirected within this controller only (#2672)', async () => {
    setOperatorToken('stored-key')
    fakeBackend((call) => call.path === 'agent-bridge/token' ? { body: { token: 'ticket-1', expires_in: 60 } } : { body: {} })
    await pasteBridgeAttachment('team:1.0', 1, { submit: false })
    const paste = calls.find((call) => call.path.endsWith('/paste'))!
    expect(credentialsOf(paste)).toEqual([KEY, 'x-synth-city-terminal-token'])
    expect(paste.mode).toBe('same-origin')
  })
})

describe('apiFetch carries the stored key like apiClient (#2202 parity)', () => {
  const signinRequired = { status: 401, body: { detail: 'signin_required' } }
  const keyOr401 = (ok: Answer) => (call: Call): Answer => call.headers[KEY] === 'stored-key' ? ok : signinRequired

  it.each([
    ['the backup download', () => apiDownload('backup/7/download', 'nightly.zip'), 'backup/7/download',
      { body: new Blob(['zip']), headers: { 'Content-Disposition': 'attachment; filename="nightly.zip"' } }],
    ['a migrated read (all available plugins)', () => apiFetch('plugins/available'), 'plugins/available', { body: { plugins: [] } }],
  ] as const)('%s: before sign-in is known, the first request carries a stored key', async (_name, run, path, ok) => {
    setOperatorToken('stored-key')
    fakeBackend(keyOr401(ok))
    window.history.pushState({}, '', '/harnesses?scope_user=alice')
    try {
      await run()
    } finally {
      window.history.pushState({}, '', '/')
    }
    const reads = calls.filter((call) => call.path === path)
    expect(reads.map(credentialsOf)).toEqual([[KEY]])
    expect(reads[0].headers['x-harness-scope-user']).toBe('alice')
  })

  it('a migrated write refused with signin_required is not retried', async () => {
    setOperatorToken('stored-key')
    vi.stubGlobal('confirm', () => true)
    fakeBackend(() => signinRequired)
    render(<MarketplaceManager marketplaces={[MARKETPLACE]} onRefresh={noop} />)
    await userEvent.click(screen.getByTitle('Remove marketplace'))
    await waitFor(() => expect(calls.length).toBe(1))
    expect(calls[0].method).toBe('DELETE')
    expect(calls[0].headers[KEY]).toBe('stored-key')
  })
})

describe('the backup download (#2202)', () => {
  it('saves the blob under the server file name, revokes the URL, and reports a refusal in words', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const clicks: string[] = []
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { clicks.push(this.download) })
    try {
      fakeBackend(answers)
      await apiDownload('backup/7/download', 'nightly.zip')
      expect(clicks).toEqual(['nightly-2026.zip'])
      expect(URL.createObjectURL).toHaveBeenCalledTimes(1)
      // #2286: Safari reads the blob after the click returns, so the URL stays valid for a while before it is revoked.
      vi.advanceTimersByTime(1000)
      expect(URL.revokeObjectURL).not.toHaveBeenCalled()
      vi.runAllTimers()
      expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:fake')

      fakeBackend(() => ({ status: 404, body: { detail: 'Backup not found' } }))
      await expect(apiDownload('backup/7/download', 'nightly.zip')).rejects.toThrow('Backup not found')
    } finally {
      click.mockRestore()
      vi.useRealTimers()
    }
  })
})

describe('the usage export (#2202, V2 review 269)', () => {
  it('saves the export under the server file name, through the credentialed request', async () => {
    const clicks: string[] = []
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { clicks.push(this.download) })
    try {
      setUserSession('sess-1')
      fakeBackend(answers)
      render(<ExportCard projectPath={null} />)
      await userEvent.click(screen.getByRole('button', { name: /Download/ }))
      await waitFor(() => expect(clicks).toEqual(['usage-daily-2026-12-10.csv']))
      const call = calls.find((c) => c.path === 'usage/export')!
      expect(credentialsOf(call)).toEqual([SESSION])
    } finally {
      click.mockRestore()
    }
  })
})
