import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active edits seeded Claude settings and reports an invalid rule pattern', async ({ page }) => {
  await atDesktopAndPhone(page, 'config', async viewport => {
    await expect(page.getByRole('heading', { name: 'Configuration', exact: true })).toBeVisible()
    const language = page.getByRole('textbox', { name: 'Language', exact: true })
    const save = page.getByRole('button', { name: 'Save Changes', exact: true })
    const before = viewport === 'desktop' ? 'en' : 'fr'
    const after = viewport === 'desktop' ? 'fr' : 'de'

    await expect(language).toHaveValue(before)
    await language.fill(after)
    await save.click()
    await expect(page.getByText('Settings saved successfully', { exact: true })).toBeVisible()
    await page.reload()
    await expect(language).toHaveValue(after)

    const denyRules = page.getByRole('button', { name: /Deny Blocked operations/ }).locator('..')
    await denyRules.getByRole('button', { name: 'Add', exact: true }).click()
    const rule = page.getByRole('dialog', { name: 'Add Deny Rule' })
    await rule.getByRole('combobox').click()
    await page.getByRole('option', { name: /^Read\b/ }).click()
    await rule.getByRole('textbox').fill('./private:*')
    await rule.getByRole('button', { name: 'Add Rule', exact: true }).click()
    await expect(rule.getByText(/pattern inside Tool\(\.\.\.\) is deprecated/)).toBeVisible()
    await rule.getByRole('button', { name: 'Cancel' }).click()
    await expect(save).toBeDisabled()
  })
})
