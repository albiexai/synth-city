import type { Page } from '@playwright/test'
import { REFUSED_KEY_READS, submitKeyOnSignIn } from '../support/director-key'
import { expect, test } from '../support/guard'
import { watchEarlyReads } from '../support/person'

// #515, #2665: the emergency key, entered on the sign-in page, opens Audit. A cancelled or refused key shows no event
// and no count, and forgetting the key takes the loaded events off the page (#659). Design reference: screen 16.

const KEY_STORAGE = 'albiex-synth-city.agent-teams.operator-token'
const EVENT_COUNT = /\b\d+\s+(audit\s+)?events?\b/i

const storedKey = (page: Page) => page.evaluate(key => window.sessionStorage.getItem(key), KEY_STORAGE)

/** The sign-in page that leads back to Audit. */
async function openSignIn(page: Page): Promise<void> {
  await page.goto('/sign-in?returnTo=%2Finsights%2Faudit')
  await expect(page.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
}

async function expectNoEvents(page: Page): Promise<void> {
  await expect(page.getByTestId('audit-feed-row')).toHaveCount(0)
  await expect(page.locator('main')).not.toContainText('Total audit events matching filters')
  await expect(page.locator('main')).not.toContainText(EVENT_COUNT)
}

test.describe('with no credential', () => {
  test.use({ person: 'nobody' })

  test('@active the emergency key entered on the sign-in page opens Audit with its events', async ({ page, guard }) => {
    const leaves = watchEarlyReads(page)
    await openSignIn(page)
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await submitKeyOnSignIn(page)
    await expect(page).toHaveURL(url => url.pathname === '/insights/audit')
    await expect(page.getByRole('group', { name: 'Using the emergency key' })).toBeVisible()
    await expect(page.getByTestId('audit-feed-row').first()).toBeVisible()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await page.waitForLoadState('networkidle')
    await leaves(guard, [])
  })

  test('@active a cancelled key stays on the sign-in page, with no event and no count', async ({ page }) => {
    await openSignIn(page)
    await page.getByRole('button', { name: 'Use the emergency key' }).click()
    await page.getByRole('dialog').getByRole('button', { name: /cancel/i }).click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(page).toHaveURL(url => url.pathname === '/sign-in')
    expect(await storedKey(page)).toBeNull()
    await expectNoEvents(page)
  })

  test('@active a wrong key is refused on the sign-in page, with no event and no count', async ({ page, guard }) => {
    guard.expectStatus('GET', REFUSED_KEY_READS, 401)
    await openSignIn(page)
    await submitKeyOnSignIn(page, 'wrong-director-key-0000000000000')
    await expect(page.getByRole('dialog')).toContainText('That key was rejected. Check it and try again.')
    await expect(page).toHaveURL(url => url.pathname === '/sign-in')
    expect(await storedKey(page)).toBeNull()
    await expectNoEvents(page)
  })

  test('@active Forget key takes the loaded events and counts off the page (#659)', async ({ page, guard }) => {
    const leaves = watchEarlyReads(page)
    await openSignIn(page)
    await submitKeyOnSignIn(page)
    await expect(page.getByTestId('audit-feed-row').first()).toBeVisible()
    await expect(page.locator('main')).toContainText('Total audit events matching filters')

    await page.getByRole('button', { name: 'Forget key' }).click()
    await expect(page).toHaveURL(url => url.pathname === '/sign-in')
    expect(await storedKey(page)).toBeNull()
    await expectNoEvents(page)
    await page.waitForLoadState('networkidle')
    await leaves(guard, [])
  })
})

test.describe('with a stored key', () => {
  test.use({ person: 'key' })

  test('@active the events load on entry', async ({ page, guard }) => {
    const leaves = watchEarlyReads(page)
    await page.goto('/insights/audit')
    await expect(page.getByRole('group', { name: 'Using the emergency key' })).toBeVisible()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(page.locator('main').getByText(/continuation|refused|request/i).first()).toBeVisible()
    await page.waitForLoadState('networkidle')
    await leaves(guard, [])
  })
})
