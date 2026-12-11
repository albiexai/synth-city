import { vi } from 'vitest'
import { fixtureFetch as factoryFixtureFetch } from './factory'

// #2221: the app-wide reads (projects, presets, providers) wait for the first /auth/status when no credential is held,
// so a suite that renders those providers must answer it. Answering it here, with sign-in off, keeps the status read out
// of the requests a suite counts, and it keeps the suite on the real sign-in-off path instead of the fail-open one.
type Fetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>
const SIGNIN_OFF = { signin_enabled: false, device_flow_enabled: false }

/** `next`, with GET auth/status answered here (sign-in off unless `signinEnabled`); every other request goes to `next`. */
export function answeringAuthStatus(
  next: (input: never, init?: never) => Promise<Response> | Response,
  signinEnabled = false,
): Fetch {
  return async (input, init) => {
    const path = new URL(String(input instanceof Request ? input.url : input), 'http://fixture.test').pathname
    if (!path.endsWith('/auth/status')) return (next as unknown as Fetch)(input, init)
    return new Response(JSON.stringify({ ...SIGNIN_OFF, signin_enabled: signinEnabled }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })
  }
}

/** The factory's fixtureFetch, with /auth/status answered (sign-in off) and left out of `requests`. */
export function fixtureFetch(...args: Parameters<typeof factoryFixtureFetch>): ReturnType<typeof factoryFixtureFetch> {
  const fixture = factoryFixtureFetch(...args)
  vi.stubGlobal('fetch', answeringAuthStatus(globalThis.fetch))
  return fixture
}

/** For a suite that mocks features/auth/api: the module with fetchAuthStatus answering sign-in off. */
export function withSigninOffStatus<T extends object>(original: T): T {
  return { ...original, fetchAuthStatus: async () => SIGNIN_OFF }
}
