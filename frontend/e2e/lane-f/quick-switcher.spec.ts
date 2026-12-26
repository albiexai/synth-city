import type { Page } from '@playwright/test'
import { expect, test } from '../support/guard'

// #2171: the quick switcher opens with the shortcut, finds a team by name, and Enter opens the team page.
// @active since #2171 merged.

// The server runs only 3 heavy reads at one time. /work makes one and the switcher makes two. The team page makes three
// more. So the journey waits for the first three answers before it opens the team; otherwise a read there can get 429.
const FIRST_READS = [
  /\/api\/v1\/factory\/work-items\?category=open$/,
  /\/api\/v1\/factory\/work-items\?limit=100$/,
  /\/api\/v1\/factory\/campaigns\?status=all&limit=50$/,
]
const TEAM_READS = [
  /\/api\/v1\/factory\/work-items\?team_id=\d+&limit=1$/,
  /\/api\/v1\/factory\/work-items\?team_id=\d+&category=open&/,
  /\/api\/v1\/agent-teams\/presets\/\d+\/human-actions$/,
]
const answers = (page: Page, urls: RegExp[]) => Promise.all(urls.map((url) => page.waitForResponse(url)))

test('@active the shortcut opens the switcher, a team name finds the team, Enter opens it', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const firstReads = answers(page, FIRST_READS)
  await page.goto('/work')
  await expect(page.locator('main')).toBeVisible()
  const mac = await page.evaluate(() => /mac/i.test(navigator.platform))
  await page.keyboard.press(mac ? 'Meta+K' : 'Control+K')
  const dialog = page.getByRole('dialog', { name: 'Go to' })
  await expect(dialog).toBeVisible()
  const field = dialog.getByRole('combobox', { name: 'Go to' })
  await expect(field).toBeFocused()
  await field.fill('release crew')
  await expect(dialog.getByRole('option', { name: /^Release crew/ })).toBeVisible()
  await expect(dialog.getByRole('option').first()).toHaveAttribute('aria-selected', 'true')
  await firstReads
  const teamReads = answers(page, TEAM_READS)
  await field.press('Enter')
  await expect(dialog).toBeHidden()
  await expect(page).toHaveURL(/\/teams\/\d+$/)
  await teamReads // The guard fails this journey if one of them gets 429.
})
