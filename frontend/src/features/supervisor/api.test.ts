import { afterEach, expect, it, vi } from 'vitest'
import { fetchSupervisorTicket, getSupervisorSession, launchSupervisor, listSupervisorSessions, restartSupervisor, stopSupervisor, supervisorTerminalUrl } from './api'

afterEach(() => vi.unstubAllGlobals())

function serve() {
  const calls: { method: string; path: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (resource: string, options?: RequestInit) => {
    calls.push({
      method: options?.method ?? 'GET', path: new URL(resource, 'http://localhost').pathname.replace(/^\/api\/v1\//, ''),
      body: typeof options?.body === 'string' ? JSON.parse(options.body) : undefined,
    })
    return Response.json([])
  }))
  return calls
}

it('sends each call to its route with the fields of the S4 schema', async () => {
  const calls = serve()
  const request = { preset_id: 7, scope_id: 21, provider: 'codex-cli' as const, model: null, permission_mode: 'ask', confirm_external_stopped: true }

  await listSupervisorSessions()
  await getSupervisorSession(5)
  await launchSupervisor(request)
  await stopSupervisor(5)
  await restartSupervisor(5, 'plain')

  expect(calls).toEqual([
    { method: 'GET', path: 'supervisor-sessions', body: undefined },
    { method: 'GET', path: 'supervisor-sessions/5', body: undefined },
    { method: 'POST', path: 'supervisor-sessions', body: request },
    { method: 'POST', path: 'supervisor-sessions/5/stop', body: undefined },
    { method: 'POST', path: 'supervisor-sessions/5/restart', body: { mode: 'plain' } },
  ])
})

it('requests the selected purpose and uses the same purpose on the same-origin WebSocket', async () => {
  const calls = serve()
  await fetchSupervisorTicket(5, 'type')
  expect(calls).toEqual([{ method: 'GET', path: 'supervisor-sessions/5/terminal-ticket', body: undefined }])
  const request = new URL(String(vi.mocked(fetch).mock.calls[0]?.[0]), window.location.href)
  expect(request.searchParams.get('purpose')).toBe('type')
  const socket = new URL(supervisorTerminalUrl(5, 'type'))
  expect(socket.host).toBe(window.location.host)
  expect(socket.pathname).toBe('/api/v1/supervisor-sessions/5/terminal')
  expect(socket.searchParams.get('purpose')).toBe('type')
  // Without it the controller takes this page for an old client (#3563).
  expect(socket.searchParams.get('sizes')).toBe('1')
})
