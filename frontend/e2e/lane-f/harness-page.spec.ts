import type { Locator, Page } from '@playwright/test'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'

// #524: every native page has a plain name and a one-line purpose on the
// harness page; no code name or access code is visible outside "Technical
// details"; the summary URL no longer shows a second harness picker.
// Design reference: screen 19 (harness page).
// @active since #524 merged. The code-name check ignores the plain names and the count
// phrases of the tiles (elements with data-plain): "Slash commands" and "3 hooks" are plain words.

// Code names of the native surfaces, and access codes. A plain name such as
// "MCP servers" or "Settings" is fine; the lowercase code name is not.
const CODE_NAMES = /\b(config|mcp|plugins|commands|hooks|permissions|agents|skills|memory|backup|output-styles|output styles|statusline|sessions|plans|context|usage|summary)\b/
const ACCESS_CODES = /write capable|read only|write_capable|read_only/i

async function plainText(region: Locator): Promise<string> {
  return region.evaluate(root => {
    const clone = root.cloneNode(true) as Element
    clone.querySelectorAll('details').forEach(details => {
      if (/technical details/i.test(details.querySelector('summary')?.textContent ?? '')) details.remove()
    })
    clone.querySelectorAll('[data-plain]').forEach(element => element.remove())
    return (clone.textContent ?? '').replace(/\s+/g, ' ')
  })
}

for (const harness of ['claude-code', 'codex-cli']) {
  test(`@active ${harness}: each native page has a plain name and a one-line purpose`, async ({ page }) => {
    await page.goto(`/harnesses/${harness}`)
    const links = page.locator(`main a[href^="/harnesses/${harness}/"]`)
    await expect(links.first()).toBeVisible()
    for (const link of await links.all()) {
      const name = (await link.innerText()).trim()
      expect(name, 'a plain name starts with a capital letter').toMatch(/^[A-Z]/)
      expect(name).not.toMatch(ACCESS_CODES)
      const entry = link.locator('xpath=ancestor::*[self::li or self::article or contains(@class,"border")][1]')
      const purpose = (await entry.innerText()).replace(name, '').trim()
      expect(purpose.length, `a one-line purpose for ${name}`).toBeGreaterThan(10)
    }
  })

  test(`@active ${harness}: no code name or access code outside Technical details`, async ({ page }) => {
    await page.goto(`/harnesses/${harness}`)
    await expect(page.locator('main')).toBeVisible()
    const text = await plainText(page.locator('main'))
    expect(text).not.toMatch(CODE_NAMES)
    expect(text).not.toMatch(ACCESS_CODES)
  })
}

test('@active the summary URL shows no second harness picker', async ({ page }) => {
  await page.goto('/harnesses/claude-code/summary')
  await expect(page.locator('main')).toBeVisible()
  // Today the summary repeats an "Agent Providers" picker: one button for each
  // harness, the current one marked "Selected". The harness is already chosen.
  const otherHarness = /Codex|GitHub Copilot CLI|OpenCode CLI|^Pi\b/
  await expect(page.locator('main').getByRole('button', { name: otherHarness })).toHaveCount(0)
  await expect(page.locator('main select, main [role="combobox"]').filter({ hasText: otherHarness })).toHaveCount(0)
  await expect(page.locator('main').getByText('Selected', { exact: true })).toHaveCount(0)
})

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the harness page meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await page.goto('/harnesses/claude-code')
    await expect(page.locator('main a[href^="/harnesses/claude-code/"]').first()).toBeVisible()
    const failures = await contrastFailures(page.locator('main'))
    expect(failures, JSON.stringify(failures)).toEqual([])
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}

// #1775: the summary (/harnesses/:id/summary opens the harness page) counts the seeded native data on its tiles, and a
// tile opens its page, at desktop and phone widths. Other journeys edit the same seed, so a count only has to be a
// number above zero. When one data source cannot be read, the tiles and links stay and every count is left out: an
// unknown count is never shown as zero.
const VIEWPORTS = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'phone', width: 390, height: 844 },
] as const
const HOOKS_READ = /\/api\/v1\/hooks(\?|$)/

/** The count line of the tile whose page link has this name. */
function tileCount(page: Page, name: string): Locator {
  return page.locator('main li').filter({ has: page.getByRole('link', { name, exact: true }) }).locator('[data-plain="count"]')
}

test('@active the summary counts the seeded native data and a tile opens its page', async ({ page }) => {
  for (const { name, width, height } of VIEWPORTS) {
    await test.step(`${name} (${width}px)`, async () => {
      await page.setViewportSize({ width, height })
      await page.goto('/harnesses/claude-code/summary')
      await expect(page).toHaveURL(/\/harnesses\/claude-code$/)
      await expect(tileCount(page, 'Hooks')).toHaveText(/^[1-9]\d* hooks?$/)
      await expect(tileCount(page, 'MCP servers')).toHaveText(/^[1-9]\d* servers?$/)
      await expect(tileCount(page, 'Permissions')).toHaveText(/^[1-9]\d* rules?$/)
      await page.locator('#main-content').getByRole('link', { name: 'Hooks', exact: true }).click()
      await expect(page).toHaveURL(/\/harnesses\/claude-code\/hooks$/)
      await expect(page.getByRole('heading', { name: 'Hooks', exact: true })).toBeVisible()
      await expect(page.locator('main').getByText('PreToolUse').first()).toBeVisible()
    })
  }
})

test('@active a summary source that cannot be read leaves every count out, never zero', async ({ page, guard }) => {
  guard.expectStatus('GET', HOOKS_READ, 503)
  await page.route(HOOKS_READ, route => route.fulfill({ status: 503, json: { detail: 'Unavailable' } }))
  for (const { name, width, height } of VIEWPORTS) {
    await test.step(`${name} (${width}px)`, async () => {
      await page.setViewportSize({ width, height })
      const failed = page.waitForResponse(response => HOOKS_READ.test(response.url()) && response.status() === 503)
      await page.goto('/harnesses/claude-code/summary')
      await expect(page).toHaveURL(/\/harnesses\/claude-code$/)
      await failed
      await page.waitForLoadState('networkidle')
      await expect(page.locator('#main-content').getByRole('link', { name: 'Hooks', exact: true })).toBeVisible()
      await expect(page.locator('main [data-plain="count"]')).toHaveCount(0)
      await expect(page.locator('main').getByText(/^0 /)).toHaveCount(0)
      // The other pages stay reachable.
      await page.getByRole('link', { name: 'MCP servers', exact: true }).click()
      await expect(page).toHaveURL(/\/harnesses\/claude-code\/mcp$/)
      await expect(page.getByRole('heading', { name: 'MCP servers' }).first()).toBeVisible()
    })
  }
})
