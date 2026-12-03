import { expect, test } from '../support/guard'
import { atDesktopAndPhone, withFailedRequest } from './support'

test('@active toggles an installed plugin and reports a rejected toggle', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/plugins\/release-notes\/toggle(?:\?|$)/
  const error = 'Could not update the plugin settings'
  guard.expectStatus('POST', endpoint, 500)

  await atDesktopAndPhone(page, 'plugins', async () => {
    await expect(page.getByRole('heading', { name: 'Plugins', exact: true })).toBeVisible()
    const enable = page.getByRole('switch', { name: 'Enable release-notes' })
    const disable = page.getByRole('switch', { name: 'Disable release-notes' })

    await expect(enable).not.toBeChecked()
    await enable.click()
    await expect(disable).toBeChecked()
    await page.reload()
    await expect(disable).toBeChecked()

    await withFailedRequest(page, 'POST', endpoint, error, async () => {
      await disable.click()
      await expect(page.getByText(error, { exact: true })).toBeVisible()
    })
    await page.reload()
    await expect(disable).toBeChecked()

    await disable.click()
    await expect(enable).not.toBeChecked()
  })
})
