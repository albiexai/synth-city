import type { Page } from '@playwright/test'
import { expect, test } from '../support/guard'

// #2169: the sidebar reaches a harness page in three levels, Harnesses › a harness › a page, by keyboard only.
// @active since #2169 merged.

/** Press Tab until the focused element matches `selector`. */
async function tabTo(page: Page, selector: string, maxTabs = 80) {
  for (let tab = 0; tab < maxTabs; tab++) {
    await page.keyboard.press('Tab')
    if (await page.evaluate((match) => document.activeElement?.matches(match) ?? false, selector)) return
  }
  throw new Error(`keyboard: Tab never reached ${selector}`)
}

test('@active Harnesses › a harness › a page, by keyboard only', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/')
  const nav = page.getByRole('navigation', { name: 'Main navigation' })
  await expect(nav.getByRole('link', { name: 'Harnesses' })).toBeVisible()

  await tabTo(page, 'nav[aria-label="Main navigation"] button[aria-label="Expand Harnesses"]')
  await page.keyboard.press('Enter')
  await expect(nav.getByRole('button', { name: 'Collapse Harnesses' })).toHaveAttribute('aria-expanded', 'true')
  // The harness rows come from the provider registry: wait for them before tabbing to one.
  await expect(nav.locator('button[aria-controls^="nav-harness-"]').first()).toBeVisible()

  await tabTo(page, 'nav[aria-label="Main navigation"] button[aria-label^="Expand "]')
  const harness = (await page.evaluate(() => document.activeElement?.getAttribute('aria-controls') ?? '')).replace('nav-harness-', '')
  expect(harness).not.toBe('')
  await page.keyboard.press('Enter')
  const pages = page.locator(`#nav-harness-${harness} a`)
  await expect(pages.first()).toBeVisible()
  const href = await pages.first().getAttribute('href')
  expect(href).toMatch(new RegExp(`^/harnesses/${harness}/[a-z-]+$`))

  await tabTo(page, `#nav-harness-${harness} a`)
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(new RegExp(`${href}$`))
  await expect(nav.getByRole('link', { name: 'Harnesses' })).toHaveAttribute('aria-current', 'page')
  await expect(page.locator(`#nav-harness-${harness} a[href="${href}"]`)).toHaveAttribute('aria-current', 'page')
})
