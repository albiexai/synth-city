import type { Locator, Page } from '@playwright/test'
import { DIRECTOR_KEY } from '../support/director-key'
import { expect, test } from '../support/guard'
import { atDesktopAndPhone, withFailedRequest } from './support'

const command = '/api/v1/commands/user/draft-release-note.md'
const archiveEntry = '.claude/commands/draft-release-note.md'

async function prepareRestore(page: Page, name: string) {
  const backup = page.locator('div.rounded-xl').filter({
    has: page.getByRole('heading', { name, exact: true }),
  }).filter({ has: page.getByTitle('Restore backup', { exact: true }) }).last()
  await backup.getByTitle('Restore backup', { exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Restore Backup', exact: true })
  const next = dialog.getByRole('button', { name: 'Next', exact: true })
  await next.click()
  await next.click()
  await dialog.getByRole('checkbox', { name: /Select All/ }).uncheck()
  await dialog.getByRole('checkbox', { name: archiveEntry, exact: true }).check()
  await next.click()
  const install = dialog.getByRole('switch')
  if (await install.count()) await install.click()
  await next.click()
  await expect(dialog.getByText('1 files', { exact: true })).toBeVisible()
  return dialog
}

async function createBackup(page: Page, name: string): Promise<Locator> {
  await page.getByRole('button', { name: 'Create Backup', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Create Backup', exact: true })
  await dialog.getByRole('textbox', { name: 'Backup Name' }).fill(name)
  await dialog.getByRole('button', { name: 'Next', exact: true }).click()
  await dialog.getByRole('button', { name: 'Next', exact: true }).click()
  await dialog.getByRole('button', { name: 'Create Backup', exact: true }).click()
  await expect(dialog.getByRole('heading', { name: 'Backup Created!' })).toBeVisible()
  await dialog.getByRole('button', { name: 'Close', exact: true }).last().click()
  return page.getByRole('heading', { name, exact: true })
}

test('@active restores an archived command and handles a rejected restore', async ({ page, guard }) => {
  const restore = /\/api\/v1\/backup\/\d+\/restore(?:\?|$)/
  const error = 'Could not restore the selected file'
  const edited = 'Draft the release notes from the revised change list.'
  const headers = { 'X-Synth-City-Operator-Token': DIRECTOR_KEY }
  guard.expectStatus('POST', restore, 500)

  await atDesktopAndPhone(page, 'backup', async viewport => {
    await expect(page.getByRole('heading', { name: 'Backup & Restore', exact: true })).toBeVisible()
    const read = await page.request.get(command)
    expect(read.ok()).toBe(true)
    const original = (await read.json()).content
    expect(original).toContain('Group the changes by area')
    const name = `release-config-${viewport}-${Date.now()}`
    const savedBackup = await createBackup(page, name)
    await expect(savedBackup).toBeVisible()
    const update = await page.request.put(command, { headers, data: { content: edited } })
    expect(update.ok()).toBe(true)
    let restoredByBackup = false
    try {
      const dialog = await prepareRestore(page, name)
      const restoreButton = dialog.getByRole('button', { name: 'Restore Backup', exact: true })
      await withFailedRequest(page, 'POST', restore, error, async () => {
        await restoreButton.click()
        await expect(dialog.getByText(error, { exact: true })).toBeVisible()
      })
      const afterFailure = await page.request.get(command)
      expect(afterFailure.ok()).toBe(true)
      expect((await afterFailure.json()).content.trim()).toBe(edited)

      await restoreButton.click()
      await expect(dialog.getByRole('heading', { name: 'Restore Complete' })).toBeVisible()
      const restored = await page.request.get(command)
      expect(restored.ok()).toBe(true)
      expect((await restored.json()).content).toBe(original)
      restoredByBackup = true
    } finally {
      if (!restoredByBackup) {
        const reset = await page.request.put(command, { headers, data: { content: original } })
        expect(reset.ok()).toBe(true)
      }
    }
  })
})
