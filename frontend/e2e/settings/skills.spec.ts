import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active opens an installed skill and reports its missing local executable', async ({ page }) => {
  await atDesktopAndPhone(page, 'skills', async () => {
    await expect(page.getByRole('heading', { name: 'Skills', exact: true })).toBeVisible()
    await page.getByRole('heading', { name: 'release-checklist', exact: true }).click()
    const dialog = page.getByRole('dialog', { name: 'release-checklist' })
    await expect(dialog.getByText('Compare the draft notes with the changelog before publishing.')).toBeVisible()
    await expect(dialog.getByText('synth-e2e-release-linter', { exact: true })).toBeVisible()
    await expect(dialog.getByText('manual install required', { exact: true })).toBeVisible()

    // This fixture requires only a local executable. The installer reports it without installing packages.
    await dialog.getByRole('button', { name: 'Install Dependencies' }).click()
    await expect(dialog.getByRole('button', { name: 'Installation had errors 1 failed' })).toBeVisible()
    await expect(dialog.getByText("Binary 'synth-e2e-release-linter' not found. Install it manually.")).toBeVisible()
  })
})
