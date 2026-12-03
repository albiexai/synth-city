import { expect, test } from '../support/guard'
import { atDesktopAndPhone, expectRejectedSave } from './support'

test('@active edits a seeded slash command and reports a failed save', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/commands\/user\/draft-release-note\.md(?:\?|$)/
  const seeded = 'Draft a release note from the change list.'
  const desktop = 'Draft release notes with migration notes.'
  const phone = 'Draft release notes with upgrade steps.'
  guard.expectStatus('PUT', endpoint, 500)

  await atDesktopAndPhone(page, 'commands', async viewport => {
    await expect(page.getByRole('heading', { name: 'Slash Commands', exact: true })).toBeVisible()
    const command = page.getByRole('heading', { name: '/draft-release-note', exact: true })
    const edit = page.getByRole('button', { name: 'Edit', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Edit Command' })
    const description = dialog.getByRole('textbox', { name: 'Description (Optional)' })
    const save = dialog.getByRole('button', { name: 'Save Changes', exact: true })
    const saved = viewport === 'desktop' ? desktop : phone

    await expect(command).toBeVisible()
    await edit.click()
    await expect(description).toHaveValue(viewport === 'desktop' ? seeded : desktop)
    await description.fill(saved)
    await save.click()
    await expect(page.getByText('Command saved successfully', { exact: true })).toBeVisible()

    await page.reload()
    await expect(page.getByText(saved, { exact: true })).toBeVisible()
    await edit.click()
    await description.fill('This revision should be rejected.')
    await expectRejectedSave(page, endpoint, save, 'Could not write the command file', 'Failed to save command')
    await expect(dialog).toBeVisible()
    await page.reload()
    await expect(page.getByText(saved, { exact: true })).toBeVisible()
  })
})
