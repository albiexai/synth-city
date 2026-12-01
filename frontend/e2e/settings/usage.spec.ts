import { expect, test } from '../support/guard'
import { atDesktopAndPhone, withFailedRequest } from './support'

test('@active filters seeded usage and can recover from a failed read', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/usage\/summary(?:\?|$)/
  guard.expectStatus('GET', endpoint, 500)

  await atDesktopAndPhone(page, 'usage', async () => {
    await expect(page.getByRole('heading', { name: 'Usage Tracking' })).toBeVisible()
    await expect(page.getByText('2 projects', { exact: true })).toBeVisible()

    await page.getByRole('combobox').filter({ hasText: 'All Projects' }).click()
    await page.getByRole('option', { name: 'sample-app', exact: true }).click()
    await expect(page.getByText('1 projects', { exact: true })).toBeVisible()
    const sampleCost = page.getByRole('heading', { name: '$0.1200', exact: true })
    await expect(sampleCost).toBeVisible()

    await page.getByRole('tab', { name: 'Daily', exact: true }).click()
    await expect(page.getByText('Token usage by day (1 days)', { exact: true })).toBeVisible()
    await page.getByRole('tab', { name: 'Monthly', exact: true }).click()
    await expect(page.getByRole('tabpanel').getByText(/Total: \$0\.12/)).toBeVisible()

    const refresh = page.getByRole('button', { name: 'Refresh', exact: true })
    await withFailedRequest(page, 'GET', endpoint, 'Could not read usage summary', async () => {
      await refresh.click()
      await expect(page.getByRole('alert')).toContainText('Could not read usage data.')
    })
    await refresh.click()
    await expect(sampleCost).toBeVisible()
  })
})
