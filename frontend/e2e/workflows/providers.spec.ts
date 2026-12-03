import { withFailedRequest } from '../settings/support'
import { expect, test } from '../support/guard'
import { atDesktopAndPhone, inspectLaunchedSession, openLaunchDialog, spawnEndpoint, submitLaunch } from './support'

test('@active applies Codex launch options and reports a rejected option', async ({ page, guard }) => {
  guard.expectStatus('POST', spawnEndpoint, 500)
  const rejected = 'Could not apply the selected reasoning effort'

  await atDesktopAndPhone(page, async () => {
    const dialog = await openLaunchDialog(page, '/agent-bridge')
    const select = (label: string) => dialog.getByText(label, { exact: true }).locator('..').getByRole('combobox')
    await select('Harness').click()
    await page.getByRole('option', { name: /Codex/ }).click()
    await select('Reasoning effort').click()
    await page.getByRole('option', { name: 'Medium', exact: true }).click()
    await expect(select('Reasoning effort')).toContainText('Medium')

    await withFailedRequest(page, 'POST', spawnEndpoint, rejected, async () => {
      const response = await submitLaunch(page, dialog)
      expect(response.status()).toBe(500)
      expect(response.request().postDataJSON()).toMatchObject({ provider: 'codex-cli', reasoning_effort: 'medium' })
      await expect(dialog.getByText(rejected, { exact: true })).toBeVisible()
      await expect(select('Reasoning effort')).toContainText('Medium')
    })

    await select('Reasoning effort').click()
    await page.getByRole('option', { name: 'Low', exact: true }).click()
    const launch = await submitLaunch(page, dialog)
    await inspectLaunchedSession(page, dialog, launch, async sessionName => {
      expect(launch.request().postDataJSON()).toMatchObject({ provider: 'codex-cli', reasoning_effort: 'low' })
      await expect(page.getByText(sessionName, { exact: true }).first()).toBeVisible()
    })
  })
})
