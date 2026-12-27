import { expect, type BrowserContext, type Page } from '@playwright/test'
import { DIRECTOR_KEY } from './director-key'
// guard.ts imports this file. CREDENTIAL_HEADERS is read only inside watchEarlyReads, so the cycle is safe.
import { CREDENTIAL_HEADERS, type Guard } from './guard'

/** Who a journey's page is when it first loads. */
export type Person = 'admin' | 'member' | 'key' | 'nobody'

// Synthetic values, like DIRECTOR_KEY. scripts/e2e/seed.py stores the digest of each session.
export const SESSIONS = {
  admin: 'e2e-admin-session-000000000000000000000000',
  member: 'e2e-member-session-00000000000000000000000',
}
const ENTRIES = {
  admin: ['synthCityUserSession', SESSIONS.admin],
  member: ['synthCityUserSession', SESSIONS.member],
  key: ['albiex-synth-city.agent-teams.operator-token', DIRECTOR_KEY],
}
export const AS_ADMIN = { headers: { 'x-synth-city-user-session': SESSIONS.admin } }

/**
 * Store the person's credential before the first page load of each tab, on the instance's own origin only. A later load
 * stores nothing, so whoever signed out stays signed out. `page.request` sends no credential.
 */
export async function becomePerson(context: BrowserContext, person: Person, baseURL: string): Promise<void> {
  if (person === 'nobody') return
  const [name, value] = ENTRIES[person]
  await context.addInitScript(({ origin, name, value }) => {
    if (location.origin !== origin || sessionStorage.getItem('e2e-person')) return
    sessionStorage.setItem('e2e-person', 'stored')
    sessionStorage.setItem(name, value)
  }, { origin: new URL(baseURL).origin, name, value })
}

/**
 * Choose Sign out, and wait until the page has loaded again. The address is /sign-in before that load, as soon as the page is
 * left, so a journey that waits only for the address can start its next step in the middle of the load.
 */
export async function signOut(page: Page): Promise<void> {
  // A notification can cover the button, and hovering over one pauses its dismissal timer.
  await page.mouse.move(0, 0)
  await expect(page.locator('[data-sonner-toast]:visible')).toHaveCount(0)
  await page.getByRole('button', { name: 'Sign out options' }).click()
  await Promise.all([page.waitForEvent('load'), page.getByRole('menuitem', { name: 'Sign out', exact: true }).click()])
  await expect(page).toHaveURL(/\/sign-in$/)
}

const KEY = 'x-synth-city-operator-token'

/**
 * src/lib/api.ts sends a read without the key until it knows that sign-in is on, and repeats it once with the key. The
 * guard reports both. This leaves out only those reports: each answer to the read is either `signin_required` to a GET
 * without any credential, or a success with only the key, and each such refusal has a success of its own after it.
 */
export function watchEarlyReads(page: Page) {
  const answers: Promise<{ read: string; refused: boolean; repeated: boolean }>[] = []
  page.on('response', (response) => {
    const request = response.request()
    const { pathname, search } = new URL(request.url())
    const sent = CREDENTIAL_HEADERS.filter((name) => name in request.headers())
    const answer = async () => ({
      read: `${request.method()} ${pathname}${search}`,
      refused: request.method() === 'GET' && sent.length === 0 && response.status() === 401
        && (await response.json().catch(() => null))?.detail === 'signin_required',
      repeated: sent.join() === KEY && response.ok(),
    })
    answers.push(answer())
  })
  const unexplained = async (guard: Guard) => {
    const seen = await Promise.all(answers)
    const explained = (read: string) => {
      const own = seen.filter((answer) => answer.read === read)
      let open = 0
      for (const answer of own) {
        if (answer.refused) open += 1
        else if (answer.repeated) open = Math.max(0, open - 1)
        else return false
      }
      return own.length > 0 && open === 0
    }
    // The read of each report, or the whole report when it is about something else.
    const reads = guard.violations.map((report) => /^(?:unexpected|repeated request after) 401: (GET .+)$/.exec(report)?.[1] ?? report)
    return [...new Set(reads)].filter((read) => !explained(read))
  }
  /** Wait until only these reads are left, and take all reports away. */
  return async (guard: Guard, left: string[]) => {
    await expect.poll(() => unexplained(guard)).toEqual(left)
    await page.goto('about:blank')  // The page polls: no report comes after this.
    expect(await unexplained(guard)).toEqual(left)
    return guard.violations.splice(0).length
  }
}
