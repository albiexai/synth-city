import type { Page } from '@playwright/test'
import { expect, test } from '../support/guard'

// #507: a Director filters by team and by repository without knowing an ID.
// No input value blanks the page: an unknown URL value shows one short message
// with a reset link, and the rest of the page.
// @active: these journeys must pass (#507).
// Seeded names: team "Release crew" (items #101-#105) and "Quiet team" (no
// items); repositories "example-org/sample-app" and "example-org/quiet-lib".

const PAGES = [
  { name: 'Overview', route: '/' },
  { name: 'Work', route: '/work' },
]

async function open(page: Page, route: string, heading: string): Promise<void> {
  await page.goto(route)
  await expect(page.getByRole('heading', { name: heading, exact: true })).toBeVisible()
}

for (const { name, route } of PAGES) {
  test(`@active ${name} filters by team name`, async ({ page }) => {
    await open(page, route, name)
    await page.getByRole('button', { name: 'Filter', exact: true }).click()
    const team = page.getByRole('combobox', { name: /^Team$/ })
    await expect(team).toBeVisible()
    await expect(page.getByLabel(/Team ID/)).toHaveCount(0)
    await team.selectOption({ label: 'Quiet team' })
    await expect(page.getByText('Fix the settings page layout')).toHaveCount(0)
    await team.selectOption({ label: 'Release crew' })
    if (name === 'Work') await expect(page.getByText('Fix the settings page layout').first()).toBeVisible()
  })

  test(`@active ${name} filters by repository name`, async ({ page }) => {
    await open(page, route, name)
    await page.getByRole('button', { name: 'Filter', exact: true }).click()
    const repository = page.getByRole('combobox', { name: /^Repository$/ })
    await expect(repository).toBeVisible()
    await expect(page.getByLabel(/Repository scope ID/)).toHaveCount(0)
    await repository.selectOption({ label: 'example-org/quiet-lib' })
    await expect(page.getByText('Fix the settings page layout')).toHaveCount(0)
    await repository.selectOption({ label: 'example-org/sample-app' })
    if (name === 'Work') await expect(page.getByText('Fix the settings page layout').first()).toBeVisible()
  })

  for (const param of ['team_id=999999', 'scope_id=999999', 'team_id=not-a-number']) {
    test(`@active ${name} with an unknown ${param} keeps the page and offers a reset`, async ({ page, guard }) => {
      // The API may refuse the value once (404 or 422). The guard still fails
      // a repeat of that request.
      guard.expectStatus('GET', /\/api\/v1\/factory\//, 404)
      guard.expectStatus('GET', /\/api\/v1\/factory\//, 422)
      // The names are released only after the presets have answered, so the team reads
      // always race the scope check ahead of the names (#1207).
      let releaseNames: () => void = () => {}
      const namesHeld = new Promise<void>((resolve) => {
        releaseNames = resolve
      })
      await page.route(/\/api\/v1\/factory\/repositories\?/, async (route) => {
        await namesHeld
        await route.fallback()
      })
      const presetsAnswered = page.waitForResponse(/\/api\/v1\/agent-teams\/presets$/)
      await open(page, `${route}?${param}`, name)
      await presetsAnswered
      releaseNames()
      const reset = page.getByRole('link', { name: /reset/i })
      await expect(reset).toHaveCount(1)
      await page.getByRole('button', { name: 'Filter', exact: true }).click()
      await expect(page.getByRole('combobox', { name: /^Team$/ })).toBeVisible()
      await reset.click()
      await expect(page).not.toHaveURL(new RegExp(param))
      await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
    })
  }
}
