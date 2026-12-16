import { expect, test } from '../support/guard'

// S6b (#2380): a Supervisor belongs to a signed-in user. On a factory with sign-in off, which is how the e2e instance
// runs, Supervisor is not in the navigation, and the route says why. The page fits a phone, with no sideways scroll.
// The signed-in states are covered by Vitest (SupervisorPage.test.tsx), with the server's answers served in the test.

test.use({ viewport: { width: 390, height: 844 } })

test('@active with sign-in off, Supervisor is not in the navigation and its route says it needs sign-in', async ({ page }) => {
  await page.goto('/supervisor')
  await expect(page.getByRole('heading', { name: 'Supervisor sessions need sign-in' })).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', { name: 'Supervisor' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Launch' })).toHaveCount(0)
  const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }))
  expect(widths.document, 'the page is wider than the viewport').toBeLessThanOrEqual(widths.viewport)
})
