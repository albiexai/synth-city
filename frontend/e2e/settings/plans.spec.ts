import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active reads a saved plan and reports a missing plan', async ({ page, guard }) => {
  guard.expectStatus('GET', /\/api\/v1\/plans\/missing-release-plan-(desktop|phone)\.md(?:\?|$)/, 404)

  await atDesktopAndPhone(page, 'plans', async viewport => {
    await expect(page.getByRole('heading', { name: 'Plans', exact: true })).toBeVisible()
    await page.getByRole('heading', { name: 'Release verification', exact: true }).click()
    await expect(page).toHaveURL(/\/harnesses\/claude-code\/plans\/release-verification\.md$/)
    await expect(page.getByText('Keep the previous release artifact until checks pass.')).toBeVisible()

    const missing = `missing-release-plan-${viewport}.md`
    await page.goto(`/plans/${missing}`)
    await expect(page).toHaveURL(url => url.pathname === `/harnesses/claude-code/plans/${missing}`)
    await expect(page.getByText('Plan not found', { exact: true })).toBeVisible()
  })
})
