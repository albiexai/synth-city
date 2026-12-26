import { SESSIONS, type Person } from '../support/person'
import { CREDENTIAL_HEADERS, expect, test } from '../support/guard'

// Who a journey's page is (`person` in support/guard.ts), on an instance with required sign-in.

const SESSION = 'x-synth-city-user-session'
const people: { person: Person; shown: string; header: string }[] = [
  { person: 'admin', shown: 'Signed in as e2e-admin, admin', header: SESSION },
  { person: 'member', shown: 'Signed in as e2e-member, member', header: SESSION },
  { person: 'key', shown: 'Using the emergency key', header: 'x-synth-city-operator-token' },
]

for (const { person, shown, header } of people) {
  test.describe(person, () => {
    test.use({ person })
    test(`@active the page of ${person} has that credential from its first load`, async ({ page, guard }) => {
      const sent = new Set<string>()
      page.on('request', (request) => CREDENTIAL_HEADERS.filter((name) => name in request.headers()).forEach((name) => sent.add(name)))
      await page.goto('/teams')
      await expect(page.getByRole('group', { name: shown })).toBeVisible()
      await expect(page.getByRole('heading', { name: 'Teams', exact: true })).toBeVisible()
      expect([...sent]).toEqual([header])
      if (person !== 'key') return
      // src/lib/api.ts sends a read without the key until it knows that sign-in is on, and repeats it once with the key.
      await page.waitForLoadState('networkidle')
      const early = guard.violations.splice(0)
      expect(early.length).toBeGreaterThan(0)
      expect(early.filter((violation) => !/^(unexpected|repeated request after) 401: GET /.test(violation))).toEqual([])
    })
  })
}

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
