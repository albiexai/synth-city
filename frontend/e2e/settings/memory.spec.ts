import { expect, test } from '../support/guard'
import { atDesktopAndPhone, expectRejectedSave } from './support'

test('@active edits seeded user memory and reports a failed save', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/memory\/file\?file_path=[^&]*%2F\.claude%2FCLAUDE\.md(?:&|$)/i
  const seeded = '# Project notes\n\nUse the changelog to prepare release notes.\n'
  const desktop = '# Project notes\n\nCheck migration notes before publishing.\n'
  const phone = '# Project notes\n\nInclude upgrade steps in the release notes.\n'
  guard.expectStatus('PUT', endpoint, 500)

  await atDesktopAndPhone(page, 'memory', async viewport => {
    await expect(page.getByRole('heading', { name: 'Memory', exact: true })).toBeVisible()
    const memoryFile = page.getByText('User CLAUDE.md', { exact: true }).and(page.locator('div'))
    const dialog = page.getByRole('dialog', { name: 'User CLAUDE.md' })
    const content = dialog.getByPlaceholder('Enter markdown content...')
    const save = dialog.getByRole('button', { name: 'Save', exact: true })
    const saved = viewport === 'desktop' ? desktop : phone

    await memoryFile.click()
    await expect(content).toHaveValue(viewport === 'desktop' ? seeded : desktop)
    await content.fill(saved)
    await save.click()
    await expect(page.getByText('File saved successfully', { exact: true })).toBeVisible()

    await page.reload()
    await memoryFile.click()
    await expect(content).toHaveValue(saved)
    await content.fill('# This revision should be rejected')
    await expectRejectedSave(page, endpoint, save, 'Could not write the memory file')
    await expect(dialog).toBeVisible()
    await page.reload()
    await memoryFile.click()
    await expect(content).toHaveValue(saved)
  })
})
