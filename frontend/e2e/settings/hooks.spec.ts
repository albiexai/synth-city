import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active edits a seeded hook and requires a command before saving', async ({ page }) => {
  await atDesktopAndPhone(page, 'hooks', async viewport => {
    await expect(page.getByRole('heading', { name: 'Hooks', exact: true })).toBeVisible()
    const before = viewport === 'desktop' ? "printf 'Check generated docs\\n'" : "printf 'Check docs style\\n'"
    const after = viewport === 'desktop' ? "printf 'Check docs style\\n'" : "printf 'Check docs formatting\\n'"
    await expect(page.getByText(before, { exact: true })).toBeVisible()
    await page.getByRole('button', { name: 'Edit', exact: true }).click()

    const dialog = page.getByRole('dialog', { name: 'Edit Hook' })
    const command = dialog.getByRole('textbox', { name: 'Command', exact: true })
    const save = dialog.getByRole('button', { name: 'Save Changes', exact: true })
    await expect(command).toHaveValue(before)
    await command.clear()
    await expect(save).toBeDisabled()
    await command.fill(after)
    await expect(save).toBeEnabled()
    await save.click()
    await expect(dialog).toBeHidden()
    await page.reload()
    await expect(page.getByText(after, { exact: true })).toBeVisible()
  })
})
