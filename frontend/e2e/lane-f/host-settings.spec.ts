import { expect, test } from '../support/guard'

test.use({ person: 'admin', viewport: { width: 390, height: 844 } })

test('Host limits fit a phone with long watched folders @active', async ({ page }) => {
  const long = `/factory/${'long-folder-name-'.repeat(12)}`
  await page.route('**/api/v1/health/host/settings', async route => {
    const response = await route.fetch()
    await route.fulfill({ response, json: { ...await response.json(), added_folders: [long] } })
  })
  await page.goto('/host/settings')
  await expect(page.getByRole('heading', { name: 'Host limits' })).toBeVisible()
  await expect(page.getByText(long, { exact: true })).toBeVisible()
  await expect(page.getByRole('spinbutton', { name: 'Free space warning (GiB)' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Use the default limits' })).toBeVisible()
  const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }))
  expect(widths.document).toBeLessThanOrEqual(widths.viewport)
})
