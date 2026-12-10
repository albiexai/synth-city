import { expect, test } from '../support/guard'

// #2088 (S2-d1): the sign-in routes on a factory with sign-in off, as every factory runs until an admin configures
// GitHub sign-in. Nothing changes for the person: /sign-in goes back to the page it names, and a GitHub callback
// strips its code and state and posts nothing. The sign-in-on journeys are S2-d2's (#2202), on S2-d0's fake GitHub.

test('@active with sign-in off, /sign-in returns to the page it names and the header has no sign-in controls', async ({ page }) => {
  await page.goto('/sign-in?returnTo=%2Fwork')
  await expect(page).toHaveURL(/\/work$/)
  await expect(page.getByRole('heading', { name: 'Work', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Sign out' })).toHaveCount(0)
  await expect(page.getByRole('group', { name: 'Using the emergency key' })).toHaveCount(0)
})

test('@active with sign-in off, a GitHub callback strips its code and state and posts nothing', async ({ page }) => {
  const completions: string[] = []
  page.on('request', (request) => { if (request.url().includes('/auth/github/web/complete')) completions.push(request.url()) })
  await page.goto('/auth/callback?code=e2e-code&state=e2e-state')
  await expect(page).toHaveURL(/\/$/)
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  expect(page.url()).not.toContain('e2e-code')
  expect(completions).toEqual([])
})
