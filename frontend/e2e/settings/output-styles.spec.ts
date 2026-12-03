import { expect, test } from '../support/guard'
import { atDesktopAndPhone, expectRejectedSave } from './support'

test('@active edits a seeded output style and reports a rejected edit', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/output-styles\/user\/release-brief(?:\?|$)/
  const seeded = 'Write concise release summaries.'
  const desktop = 'Group release changes into concise sections.'
  const phone = 'Write a short release summary with upgrade steps.'
  guard.expectStatus('PUT', endpoint, 500)

  await atDesktopAndPhone(page, 'output-styles', async viewport => {
    await expect(page.getByRole('heading', { name: 'Output Styles', exact: true, level: 1 })).toBeVisible()
    const style = page.getByRole('heading', { name: 'release-brief', exact: true })
    const edit = page.getByRole('button', { name: 'Edit output style', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Edit Output Style: release-brief' })
    const description = dialog.getByRole('textbox', { name: 'Description', exact: true })
    const save = dialog.getByRole('button', { name: 'Save Changes', exact: true })
    const saved = viewport === 'desktop' ? desktop : phone

    await expect(style).toBeVisible()
    await edit.click()
    await expect(description).toHaveValue(viewport === 'desktop' ? seeded : desktop)
    await description.fill(saved)
    await save.click()
    await expect(page.getByText('Output style updated', { exact: true })).toBeVisible()

    await page.reload()
    await expect(page.getByText(saved, { exact: true })).toBeVisible()
    await edit.click()
    await description.fill('This revision should be rejected.')
    await expectRejectedSave(page, endpoint, save, 'Could not write the output style')
    await expect(dialog).toBeVisible()
    await page.reload()
    await expect(page.getByText(saved, { exact: true })).toBeVisible()
  })
})
