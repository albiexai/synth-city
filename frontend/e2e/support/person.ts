import { expect, type BrowserContext, type Page } from '@playwright/test'
import { DIRECTOR_KEY } from './director-key'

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
