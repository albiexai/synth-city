import { vi } from 'vitest'
import { clearOperatorToken, setOperatorToken } from '../../src/features/agent-teams/operatorAuth'
import type { AuthStatus, UserIdentity } from '../../src/features/auth/types'
import { resetAuthState } from '../../src/features/auth/useSession'
import { clearUserSession, setUserSession } from '../../src/lib/authHeaders'
import { fixtureFetch as factoryFixtureFetch } from './factory'

// #2663 (SI-C9): sign-in is on, and a suite names the person using the page. Naming one stores the credential as a loaded
// page holds it, and this helper then answers /auth/me with that person. With nobody named the page is signed out: the
// app-wide reads (projects, presets, providers) then wait, as they do in the product (#2221).
type Fetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>

export const SIGNIN_ON: AuthStatus = { signin_enabled: true, device_flow_enabled: false }
let identity: UserIdentity | null = null

function sits(person: UserIdentity | null): void {
  clearUserSession()
  clearOperatorToken()
  if (person?.credential === 'session') setUserSession('test-session')
  if (person?.credential === 'emergency_key') setOperatorToken('test-key')
  identity = person
  resetAuthState()
}

function person(
  role: UserIdentity['role'], directed: UserIdentity['directed_preset_ids'],
  credential: UserIdentity['credential'] = 'session',
): UserIdentity {
  return {
    user_id: 7, github_login: 'pat', display_name: 'Pat', role, credential, directed_preset_ids: directed,
    github_avatar_url: null,
  }
}

export const asMember = () => sits(person('member', []))
export const asDirector = (presetIds: number[]) => sits(person('member', presetIds))
export const asAdmin = () => sits(person('admin', 'all'))
export const withEmergencyKey = () => sits(person('admin', 'all', 'emergency_key'))
export const signedOut = () => sits(null)

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

/** `next`, with GET auth/status and auth/me answered here; every other request goes to `next`. */
export function answeringAuthStatus(next: (input: never, init?: never) => Promise<Response> | Response): Fetch {
  return async (input, init) => {
    const path = new URL(String(input instanceof Request ? input.url : input), 'http://fixture.test').pathname
    if (path.endsWith('/auth/status')) return json(SIGNIN_ON)
    if (path.endsWith('/auth/me')) return identity ? json(identity) : json({ detail: 'signin_required' }, 401)
    return (next as unknown as Fetch)(input, init)
  }
}

/** The factory's fixtureFetch, with the two sign-in reads answered and left out of `requests`. */
export function fixtureFetch(...args: Parameters<typeof factoryFixtureFetch>): ReturnType<typeof factoryFixtureFetch> {
  const fixture = factoryFixtureFetch(...args)
  vi.stubGlobal('fetch', answeringAuthStatus(globalThis.fetch))
  return fixture
}

/** Who is named now, for a suite that mocks features/auth/api. Such a mock imports this module inside its two
    functions, never in its factory: this module imports the mocked one, and the factory would wait for itself. */
export const namedPerson = () => identity
