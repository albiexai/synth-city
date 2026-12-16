import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active explains read-only hooks and edits a hook with a saved ID', async ({ page }) => {
  await atDesktopAndPhone(page, 'hooks', async viewport => {
    await expect(page.getByRole('heading', { name: 'Hooks', exact: true })).toBeVisible()
    const manual = page.getByText("printf 'Review handwritten docs\\n'", { exact: true })
    const readOnly = 'Read-only here because this hook has no saved ID. Edit or remove it in settings.json.'
    await expect(manual).toBeVisible()
    await expect(page.getByText(readOnly, { exact: true })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toHaveCount(1)
    await expect(page.getByRole('button', { name: 'Delete', exact: true })).toHaveCount(1)

    await manual.click()
    const details = page.getByRole('dialog', { name: 'PreToolUse' })
    await expect(details.getByText(readOnly, { exact: true })).toBeVisible()
    await expect(details.getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0)
    await expect(details.getByRole('button', { name: 'Delete', exact: true })).toHaveCount(0)
    await page.keyboard.press('Escape')
    await expect(details).toBeHidden()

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
    await expect(manual).toBeVisible()
  })
})
