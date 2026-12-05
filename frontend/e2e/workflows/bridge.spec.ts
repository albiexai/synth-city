import { withFailedRequest } from '../settings/support'
import { expect, test } from '../support/guard'
import { atDesktopAndPhone, inspectLaunchedSession, openLaunchDialog, spawnEndpoint, submitLaunch } from './support'

test('@active starts a synthetic bridge session and handles a failed start', async ({ page, guard }) => {
  guard.expectStatus('POST', spawnEndpoint, 500)
  const failure = 'Could not start the isolated harness'

  await atDesktopAndPhone(page, async () => {
    await page.goto('/cc-bridge')
    await expect(page.getByRole('heading', { name: 'Live sessions', exact: true })).toBeVisible()
    const dialog = await openLaunchDialog(page, '/agent-bridge')
    await withFailedRequest(page, 'POST', spawnEndpoint, failure, async () => {
      expect((await submitLaunch(page, dialog)).status()).toBe(500)
      await expect(dialog.getByText(failure, { exact: true })).toBeVisible()
    })
    await expect(page.getByText('Sessions (8)', { exact: true })).toBeVisible()

    await inspectLaunchedSession(page, dialog, await submitLaunch(page, dialog), async sessionName => {
      await expect(page.getByText('Sessions (9)', { exact: true })).toBeVisible()
      await expect(page.getByText(sessionName, { exact: true }).first()).toBeVisible()
    })
  })
})
