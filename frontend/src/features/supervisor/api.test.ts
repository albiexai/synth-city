import { afterEach, expect, it, vi } from 'vitest'
import { getSupervisorSession, launchSupervisor, listSupervisorSessions, restartSupervisor, stopSupervisor } from './api'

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
  const request = { preset_id: 7, scope_id: 21, provider: 'codex-cli' as const, model: null, confirm_external_stopped: true }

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
