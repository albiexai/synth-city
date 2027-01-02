import { expect, test } from '../support/guard'
import { contrastFailures, useTheme } from '../support/contrast'
import { HASH, PREVIEW, PROPOSAL, PROPOSAL_ID, SETUP_DONE, SETUP_ID } from '../../tests/fixtures/setup-proposal'

test.use({ viewport: { width: 390, height: 844 }, person: 'admin' })

for (const theme of ['light', 'dark'] as const) {
  test(`@active the complete setup proposal fits 390px in ${theme}`, async ({ page }) => {
    await useTheme(page, theme)
    await page.route('**/api/v1/factory/setup-proposals', route => route.fulfill({ json: [PROPOSAL] }))
    const plan = { ...PREVIEW.plan, computer_changes: [{ kind: 'folder_trust', path: '/home/factory/"plan": {inodes} \\ quoted' }] }
    const body = JSON.stringify({ ...PREVIEW, plan })
      .replace('"device":1,"inode":2', '"device":9007199254740995,"inode":9007199254740993')
      .replace('"device":1,"inode":3', '"device":18446744073709551615,"inode":9007199254740997')
    await page.route(`**/api/v1/factory/setup-proposals/${PROPOSAL_ID}/preview`, route => route.fulfill({ contentType: 'application/json', body }))
    await page.route(`**/api/v1/factory/setup-proposals/${PROPOSAL_ID}/approve`, route => {
      expect(route.request().postDataJSON()).toEqual({ plan_hash: HASH })
      return route.fulfill({ json: { setup_id: SETUP_ID, status: 'running' }, status: 202 })
    })
    await page.route(`**/api/v1/factory/setups/${SETUP_ID}`, route => route.fulfill({ json: SETUP_DONE }))
    await page.goto('/supervisor')
    const card = page.getByRole('region', { name: 'Setup proposals' })
    await expect(card.getByRole('button', { name: 'Review Example/Project' })).toBeVisible()
    expect(await contrastFailures(card)).toEqual([])
    await card.getByRole('button', { name: 'Review Example/Project' }).click()
    const dialog = page.getByRole('dialog', { name: 'Review setup proposal' })
    await expect(dialog.getByText(HASH)).toBeVisible()
    await expect(dialog.getByRole('region', { name: 'Repository and checkout' }).getByText('Albiex-Synth-City-Ready', { exact: true })).toBeVisible()
    await expect(dialog.getByText('Builder 2', { exact: true })).toBeVisible()
    await expect(dialog.getByRole('button', { name: 'Approve' })).toBeEnabled()
    await expect(dialog.getByText('Complete resolved plan', { exact: true })).toBeVisible()
    const completePlan = dialog.locator('pre')
    await expect(completePlan).toContainText(/"device":\s*9007199254740995\b/)
    await expect(completePlan).toContainText(/"inode":\s*9007199254740993\b/)
    await expect(completePlan).toContainText(/"device":\s*18446744073709551615\b/)
    await expect(completePlan).toContainText(/"inode":\s*9007199254740997\b/)
    await expect(completePlan).not.toContainText('9007199254740992')
    expect(await completePlan.textContent()).toContain(JSON.stringify(plan.computer_changes[0].path))
    expect(await dialog.evaluate(element => element.scrollWidth)).toBeLessThanOrEqual(await dialog.evaluate(element => element.clientWidth))
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
    expect(await contrastFailures(dialog)).toEqual([])
    await page.screenshot({ path: test.info().outputPath(`proposal-${theme}.png`) })
    await dialog.getByRole('button', { name: 'Approve' }).click()
    await expect(dialog.getByRole('button', { name: 'Confirm approval' })).toBeVisible()
    expect(await contrastFailures(dialog)).toEqual([])
    await page.screenshot({ path: test.info().outputPath(`confirmation-${theme}.png`) })
    await dialog.getByRole('button', { name: 'Confirm approval' }).click()
    await expect(dialog.getByRole('link', { name: 'Review agent launch in Teams' })).toHaveAttribute('href', '/teams/8')
    expect(await contrastFailures(dialog)).toEqual([])
  })
}
