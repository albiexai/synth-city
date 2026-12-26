import type { Page } from '@playwright/test'
import { DIRECTOR_KEY } from '../support/director-key'
import { SESSIONS, type Person } from '../support/person'
import { CREDENTIAL_HEADERS, expect, test, type Guard } from '../support/guard'

// Who a journey's page is (`person` in support/guard.ts), on an instance with required sign-in.

const SESSION = 'x-synth-city-user-session'
const KEY = 'x-synth-city-operator-token'
const people: { person: Person; shown: string; header: string }[] = [
  { person: 'admin', shown: 'Signed in as e2e-admin, admin', header: SESSION },
  { person: 'member', shown: 'Signed in as e2e-member, member', header: SESSION },
  { person: 'key', shown: 'Using the emergency key', header: KEY },
]

/**
 * src/lib/api.ts sends a read without the key until it knows that sign-in is on, and repeats it once with the key. The
 * guard reports both. This leaves out only those reports: each answer to the read is either `signin_required` to a GET
 * without any credential, or a success with only the key, and each such refusal has a success of its own after it.
 */
function watchEarlyReads(page: Page) {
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

for (const { person, shown, header } of people) {
  test.describe(person, () => {
    test.use({ person })
    test(`@active the page of ${person} has that credential from its first load`, async ({ page, guard }) => {
      const leaves = watchEarlyReads(page)
      const sent = new Set<string>()
      page.on('request', (request) => CREDENTIAL_HEADERS.filter((name) => name in request.headers()).forEach((name) => sent.add(name)))
      await page.goto('/teams')
      await expect(page.getByRole('group', { name: shown })).toBeVisible()
      await expect(page.getByRole('heading', { name: 'Teams', exact: true })).toBeVisible()
      expect([...sent]).toEqual([header])
      if (person !== 'key') return
      expect(await leaves(guard, [])).toBeGreaterThan(0)
    })
  })
}

test.describe('the exception for the early reads of a key', () => {
  test.use({ person: 'key' })

  test('@active keeps every other report, also of a refused read that is not repeated', async ({ page, guard }) => {
    const leaves = watchEarlyReads(page)
    await page.goto('/teams')
    await expect(page.getByRole('group', { name: 'Using the emergency key' })).toBeVisible()
    expect(await page.evaluate(() => fetch('/api/v1/users?e2e=unrelated').then((answer) => answer.status))).toBe(401)
    await page.evaluate(() => console.error('e2e other report'))
    await leaves(guard, ['GET /api/v1/users?e2e=unrelated', 'console error: e2e other report'])
  })

  test('@active keeps the report of a read that is refused with the key too', async ({ page, guard }) => {
    let refusals = 0
    await page.route('**/api/v1/status', (route) => KEY in route.request().headers() && refusals++ === 0
      ? route.fulfill({ status: 401, json: { detail: 'signin_required' } }) : route.fallback())
    const leaves = watchEarlyReads(page)
    await page.goto('/teams')
    await expect.poll(() => guard.violations.filter((report) => report === 'unexpected 401: GET /api/v1/status').length).toBe(2)
    // Later reads that succeed do not make up for it.
    const read = (headers: Record<string, string>) => fetch('/api/v1/status', { headers }).then((answer) => answer.status)
    for (let n = 0; n < 2; n += 1) expect(await page.evaluate(read, { [KEY]: DIRECTOR_KEY })).toBe(200)
    await leaves(guard, ['GET /api/v1/status'])
  })
})

test.describe('nobody', () => {
  test.use({ person: 'nobody' })
  test('@active a page of nobody has to sign in', async ({ page }) => {
    await page.goto('/sign-in')
    await expect(page.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
    await page.waitForLoadState('networkidle')
    await expect(page.getByRole('group', { name: /^Signed in as/ })).toHaveCount(0)
  })
})

test('@active a credential that left the page does not come back with the next load', async ({ page }) => {
  await page.goto('/teams')
  await expect(page.getByRole('group', { name: 'Signed in as e2e-admin, admin' })).toBeVisible()
  // Not "Sign out": that ends the session for every later journey too.
  const holders = (session: string) => Object.keys(sessionStorage).filter((name) => sessionStorage.getItem(name) === session)
  const [entry, ...others] = await page.evaluate(holders, SESSIONS.admin)
  expect([entry, others]).toEqual([expect.any(String), []])
  await page.evaluate((name) => sessionStorage.removeItem(name), entry)
  await page.goto('/sign-in')
  await expect(page.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
  expect(await page.evaluate(holders, SESSIONS.admin)).toEqual([])
})
