import { API_BASE_URL } from '@/lib/constants'
import { ApiHttpError, apiFetch, isSigningOut, notifyApiWrite, SIGNING_OUT_EVENT, SIGNIN_REQUIRED_EVENT } from '@/lib/api'
import { getUserSession, maySend } from '@/lib/pageCredential'
import { clearSessionStorageValue, migrateBrowserStorage, PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'

const KEY_STORAGE_KEY = PRODUCT_STORAGE_KEYS.actorKey
const TOKEN_STORAGE_KEY = PRODUCT_STORAGE_KEYS.actorToken

type BrowserActor = {
  session: string
  bearer?: string
  provisioning?: Promise<string>
}

let browserActor: BrowserActor | null = null

if (typeof window !== 'undefined') {
  window.addEventListener(SIGNING_OUT_EVENT, () => {
    if (isSigningOut()) resetActorToken()
  })
  window.addEventListener(SIGNIN_REQUIRED_EVENT, () => {
    if (browserActor) resetActorToken()
  })
}

/**
 * One external-actor row per browser tab.
 *
 * TWO values, not one, and the split is the whole point. `actor_key` is the
 * tab's durable identity; the token is only a rotating credential for it.
 * `create_actor` SELECTs on actor_key: a hit rotates token_hash on the same
 * row, a miss INSERTs a new row with a new id
 * (external_agent_mail_service.py:88-105). So re-provisioning the SAME key
 * rotates the credential and keeps the identity, and re-provisioning a NEW key
 * abandons it -- along with every thread this tab created, because the
 * ownership guard then sees a different actor and refuses with 400.
 *
 * The durable key lives in sessionStorage. Per-tab keys let each tab keep
 * its threads when credentials rotate. A signed-in bearer stays in memory
 * with the session that provisioned it.
 */
function actorKey(): string {
  const migration = migrateBrowserStorage()
  const existing = sessionStorage.getItem(KEY_STORAGE_KEY)
  if (existing) return existing
  if (migration.actorKey === 'pending') {
    throw new Error('Could not restore the Agent Mail identity. Try again when browser storage is available.')
  }
  const created = `deck-ui-${crypto.randomUUID().slice(0, 8)}`
  sessionStorage.setItem(KEY_STORAGE_KEY, created)
  return created
}

async function provision(): Promise<string> {
  // #2202: a person's own credential (their session, or the emergency key) creates the actor row.
  const response = await apiFetch('external/agent-mail/actors', {
    method: 'POST',
    body: JSON.stringify({
      actor_key: actorKey(),
      display_name: 'Synth City UI',
      kind: 'supervisor',
      description: 'Synth City browser session',
    }),
  })
  if (!response.ok) {
    throw new ApiHttpError(`Could not provision an Agent Mail credential (HTTP ${response.status})`, response.status)
  }
  return (await response.json()).token as string
}

/**
 * Discard the credential, keep the identity. This is the ONLY reset
 * authentication recovery may call.
 */
export function resetActorToken(): void {
  browserActor = null
  clearSessionStorageValue('actorToken')
}

/**
 * Become a different actor. Nothing in PR0 calls this; it exists so that a
 * later "start a fresh operator identity" affordance has one obvious place to
 * live, and so that nobody reaches for `resetActorToken` and adds the key
 * removal to it. Adding `KEY_STORAGE_KEY` to `resetActorToken` is the exact
 * regression Step 1's recovery test and Step 15's item 7 exist to catch.
 */
export function resetActorIdentity(): void {
  clearSessionStorageValue('actorKey')
  resetActorToken()
}

/**
 * Fetch through the actor credential, re-provisioning ONCE on 401 and on
 * nothing else.
 *
 * The bound matters: a pruned actor row is a 401 and is worth one retry, but a
 * 403 or a 500 retried in a loop is indistinguishable from a hung UI. This is
 * also why these calls do not go through apiClient -- it throws
 * `new Error(message)` and discards response.status (lib/api.ts:117-122), so
 * 401 could not be told apart from 403.
 *
 * #2202: these calls carry the actor's Bearer only, never the person's session or key. The Bearer is a credential
 * of its own (an agent_or_user read), and a request carries one credential.
 */
export async function actorFetch<T>(path: string, init?: RequestInit, assertCanSend?: () => void): Promise<T> {
  const session = getUserSession()
  migrateBrowserStorage()
  if (browserActor?.session !== session) {
    browserActor = session ? { session } : null
    // A persisted bearer has no association with the current web session.
    if (session) clearSessionStorageValue('actorToken')
  }
  const actor = browserActor
  const assertCurrent = () => {
    if (getUserSession() !== session || browserActor !== actor || isSigningOut() || !maySend()) {
      throw new Error('The signed-in session changed. Reopen Agent Mail and try again.')
    }
  }

  const bearerForCurrentSession = async () => {
    assertCurrent()
    if (actor) {
      if (actor.bearer) return actor.bearer
      actor.provisioning ??= provision().then((bearer) => {
        assertCurrent()
        actor.bearer = bearer
        return bearer
      }).finally(() => { actor.provisioning = undefined })
      return actor.provisioning
    }

    const stored = sessionStorage.getItem(TOKEN_STORAGE_KEY)
    if (stored) return stored
    const bearer = await provision()
    assertCurrent()
    sessionStorage.setItem(TOKEN_STORAGE_KEY, bearer)
    return bearer
  }

  const send = async (bearer: string) => {
    assertCurrent()
    assertCanSend?.()
    return fetch(`${API_BASE_URL}${path}`, {
      ...init,
      headers: {
        'Content-Type': 'application/json',
        ...init?.headers,
        Authorization: `Bearer ${bearer}`,
      },
    })
  }

  assertCanSend?.()
  const bearer = await bearerForCurrentSession()
  let response = await send(bearer)
  assertCurrent()
  if (response.status === 401) {
    // The token is gone; the key is not. provision() re-POSTs the stored key,
    // so this rotates the credential on the tab's existing actor row.
    assertCanSend?.()
    if (actor) {
      if (actor.bearer === bearer) actor.bearer = undefined
    } else {
      resetActorToken()
    }
    response = await send(await bearerForCurrentSession())
    assertCurrent()
  }
  if (!response.ok) {
    const detail = await response.json().catch(() => null)
    const message =
      typeof detail?.detail === 'string' ? detail.detail : `HTTP ${response.status}`
    throw new Error(response.status === 429 ? `Sending too fast — ${message}` : message)
  }
  const result = await response.json() as T
  assertCurrent()
  notifyApiWrite(init?.method)
  return result
}
