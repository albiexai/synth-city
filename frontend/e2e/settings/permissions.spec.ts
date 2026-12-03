import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active adds a scoped deny rule and rejects its duplicate', async ({ page, guard }) => {
  guard.expectStatus('POST', /\/api\/v1\/permissions(?:\?project_path=[^&]+)?$/, 400)

  await atDesktopAndPhone(page, 'permissions', async viewport => {
    await expect(page.getByRole('heading', { name: 'Permissions', exact: true })).toBeVisible()
    if (viewport === 'phone') {
      const projects = page.getByLabel('Project', { exact: true })
      const folder = projects.locator('optgroup[label="Team members\' folders"] option').first()
      await expect(folder).toBeAttached()
      await projects.selectOption({ value: (await folder.getAttribute('value'))! })
      await expect(page).toHaveURL(/[?&]project=/)
    }

    const denyTab = page.getByRole('tab', { name: /^Deny \(/ })
    const addRule = page.getByRole('button', { name: 'Add Deny Rule' })
    const argument = `./drafts/${viewport}/*.md`
    const pattern = `Read(${argument})`
    const dialog = page.getByRole('dialog', { name: 'Create Permission Rule' })
    const enterRule = async () => {
      await addRule.click()
      await dialog.getByText('Select a tool...', { exact: true }).click()
      await page.getByRole('option', { name: /^Read\b/ }).click()
      await dialog.getByRole('textbox').fill(argument)
      const userScope = dialog.getByText('User (applies globally)', { exact: true })
      await expect(userScope).toBeVisible()
      if (viewport === 'phone') {
        await userScope.click()
        await page.getByRole('option', { name: 'Project (applies to current project only)' }).click()
      }
      await dialog.getByRole('button', { name: 'Create Rule', exact: true }).click()
    }

    await denyTab.click()
    await expect(page.getByText('Read(./private/*.md)', { exact: true })).toBeVisible()
    await enterRule()
    await expect(dialog).toBeHidden()
    await page.reload()
    await denyTab.click()
    await expect(page.getByText(pattern, { exact: true })).toBeVisible()

    await enterRule()
    await expect(page.getByText(`Pattern already exists in deny list: ${pattern}`, { exact: true })).toBeVisible()
    await expect(dialog).toBeVisible()
    await dialog.getByRole('button', { name: 'Cancel' }).click()
    await expect(page.getByText(pattern, { exact: true })).toHaveCount(1)
  })
})
