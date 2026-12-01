import { expect, test } from '../support/guard'
import { atDesktopAndPhone, expectRejectedSave } from './support'

test('@active edits a seeded agent and reports a rejected edit', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/agents\/user\/release-editor(?:\?|$)/
  const seeded = 'Review release notes for accuracy.'
  const desktop = 'Review release notes and flag missing migrations.'
  const phone = 'Review release notes and verify upgrade steps.'
  guard.expectStatus('PUT', endpoint, 500)

  await atDesktopAndPhone(page, 'agents', async viewport => {
    await expect(page.getByRole('heading', { name: 'Agents', exact: true })).toBeVisible()
    const edit = page.getByRole('button', { name: 'Edit release-editor', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Edit Agent: release-editor' })
    const description = dialog.getByRole('textbox', { name: 'Description', exact: true })
    const save = dialog.getByRole('button', { name: 'Save Changes', exact: true })
    const saved = viewport === 'desktop' ? desktop : phone

    await edit.click()
    await expect(description).toHaveValue(viewport === 'desktop' ? seeded : desktop)
    await description.fill(saved)
    await save.click()
    await expect(page.getByText('Agent updated', { exact: true })).toBeVisible()

    await page.reload()
    await expect(page.getByText(saved, { exact: true })).toBeVisible()
    await edit.click()
    await description.fill('This revision should be rejected.')
    await expectRejectedSave(page, endpoint, save, 'Could not write the agent definition')
    await expect(dialog).toBeVisible()
    await page.reload()
    await expect(page.getByText(saved, { exact: true })).toBeVisible()
  })
})
