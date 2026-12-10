import type { Request, Response } from '@playwright/test'
import { expect, Guard, test } from '../support/guard'

// #2202: the limits of the guard's "not signed in yet" exception, which only lane-f/signin.spec.ts declares. Every
// case uses a fresh Guard and fake requests; no page or instance is involved.

const ORIGIN = 'http://127.0.0.1:4000'
const READS = /^\/api\/v1\/(projects|providers|agent-teams\/presets)$/

function request(method: string, path: string, headers: Record<string, string> = {}): Request {
  return { method: () => method, url: () => `${ORIGIN}${path}`, headers: () => headers } as unknown as Request
}

function respond(guard: Guard, req: Request, status: number): void {
  guard.onRequest(req)
  guard.onResponse({ status: () => status, request: () => req } as unknown as Response)
}

function declared(): Guard {
  const guard = new Guard(ORIGIN)
  guard.expectSigninRequired('GET', READS)
  return guard
}

test('@active the guard exempts a declared credential-less 401 before sign-in, and its repeat', () => {
  const guard = declared()
  respond(guard, request('GET', '/api/v1/providers'), 401)
  respond(guard, request('GET', '/api/v1/providers', { 'x-synth-city-user-session': 's' }), 200)
  expect(guard.violations).toEqual([])
  expect(guard.clientErrorKeys()).toEqual([])
})

test('@active the guard judges as usual every response outside the declared exception', () => {
  const cases: [string, (guard: Guard) => void][] = [
    ['a request that carried a session', g => respond(g, request('GET', '/api/v1/providers', { 'x-synth-city-user-session': 's' }), 401)],
    ['a request that carried the key', g => respond(g, request('GET', '/api/v1/projects', { 'x-synth-city-operator-token': 'k' }), 401)],
    ['a request that carried a Bearer', g => respond(g, request('GET', '/api/v1/projects', { authorization: 'Bearer t' }), 401)],
    ['a request that carried a terminal ticket', g => respond(g, request('GET', '/api/v1/projects', { 'x-synth-city-terminal-token': 't' }), 401)],
    ['a request that carried an Agent Mail session', g => respond(g, request('GET', '/api/v1/projects', { 'x-synth-city-session-token': 'm' }), 401)],
    ['an undeclared route', g => respond(g, request('GET', '/api/v1/factory/work-items'), 401)],
    ['a declared route with a query', g => respond(g, request('GET', '/api/v1/projects?all=1'), 401)],
    ['another method', g => respond(g, request('POST', '/api/v1/projects'), 401)],
    ['another status', g => respond(g, request('GET', '/api/v1/providers'), 403)],
    ['the same 401 after sign-in', g => { g.signedIn(); respond(g, request('GET', '/api/v1/providers'), 401) }],
  ]
  for (const [name, run] of cases) {
    const guard = declared()
    run(guard)
    expect(guard.violations.length, name).toBe(1)
  }
  // A journey that declares nothing is judged as before.
  const plain = new Guard(ORIGIN)
  respond(plain, request('GET', '/api/v1/providers'), 401)
  respond(plain, request('GET', '/api/v1/providers'), 200)
  expect(plain.violations).toEqual(['unexpected 401: GET /api/v1/providers', 'repeated request after 401: GET /api/v1/providers'])
})
