import type { Locator, Page } from '@playwright/test'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { enterDirectorKey } from '../support/director-key'

// #510: all text meets WCAG AA contrast in both themes, and each colour has
// one meaning across Overview, Work and Teams.
// @active: Overview, Work, the Teams roster with the selected team card, and
// the full Teams page with the Autonomy tab (#577 fixed AutonomyPanel.tsx),
// and the Agent Mail Team and Requests tabs (#611 fixed the badge tones).

const THEMES: Theme[] = ['light', 'dark']

const ACTIVE_ROUTES = [
  { name: 'Overview', route: '/', ready: 'Overview' },
  { name: 'Work', route: '/work', ready: 'Work' },
  { name: 'the Teams roster', route: '/teams/1?tab=roster', ready: 'Teams' },
]

async function open(page: Page, route: string, ready: string): Promise<void> {
  await page.goto(route)
  if (route === '/agent-mail') await enterDirectorKey(page)
  await expect(page.getByRole('heading', { name: ready, exact: true })).toBeVisible()
  await page.waitForLoadState('networkidle').catch(() => undefined)
}

function describeFailures(failures: Awaited<ReturnType<typeof contrastFailures>>): string {
  return failures.map(f => `"${f.text}" ${f.ratio}:1 < ${f.required}:1 (${f.color} on ${f.background})`).join('\n')
}

/** Convert an rgb()/rgba() CSS colour string to [hue (0-360), saturation (0-100), lightness (0-100)]. */
function rgbToHsl(css: string): [number, number, number] {
  const [r, g, b] = (css.match(/[\d.]+/g) ?? []).slice(0, 3).map(v => Number(v) / 255)
  const max = Math.max(r, g, b)
  const min = Math.min(r, g, b)
  const delta = max - min
  const l = (max + min) / 2
  if (delta === 0) return [0, 0, l * 100]
  const s = delta / (1 - Math.abs(2 * l - 1))
  let h: number
  if (max === r) h = ((g - b) / delta) % 6
  else if (max === g) h = (b - r) / delta + 2
  else h = (r - g) / delta + 4
  h *= 60
  if (h < 0) h += 360
  return [h, s * 100, l * 100]
}

function hueDistance(a: number, b: number): number {
  const diff = Math.abs(a - b) % 360
  return Math.min(diff, 360 - diff)
}

/**
 * True when an rgb()/rgba() colour is a quiet raised surface (low saturation
 * and not matching the brand `--primary` or status `--success` hue).
 */
function isQuietSurface(css: string, accentHues: number[]): boolean {
  const [h, s] = rgbToHsl(css)
  if (s > 40) return false
  if (s <= 5) return true
  return accentHues.every(accentHue => hueDistance(h, accentHue) >= 20)
}

async function themeAccentHues(page: Page): Promise<number[]> {
  return page.evaluate(() => {
    const styles = getComputedStyle(document.documentElement)
    return ['--primary', '--success']
      .map(name => Number.parseFloat(styles.getPropertyValue(name).trim()))
      .filter(Number.isFinite)
  })
}

async function backgroundOf(locator: Locator): Promise<string> {
  return locator.evaluate(element => getComputedStyle(element).backgroundColor)
}

const MAIL_TABS = [
  { name: 'Team', tab: 'Team', seen: 'F2 Frontend' },
  { name: 'Conversations', tab: 'Conversations', seen: 'stale' },
]

for (const theme of THEMES) {
  for (const { name, tab, seen } of MAIL_TABS) {
    test(`@active the Agent Mail ${name} tab meets AA contrast in the ${theme} theme`, async ({ page }) => {
      await useTheme(page, theme)
      await open(page, '/agent-mail', 'Agent Mail')
      await page.getByRole('tab', { name: tab, exact: true }).click()
      // The badges that #611 fixed must be on screen, or the check proves nothing.
      await expect(page.getByRole('tabpanel').getByText(seen, { exact: true }).first()).toBeVisible()
      await expect(page.getByText('unseen', { exact: false }).first()).toBeVisible()
      const failures = await contrastFailures(page.locator('body'))
      expect(failures, describeFailures(failures)).toEqual([])
    })
  }

  for (const { name, route, ready } of ACTIVE_ROUTES) {
    test(`@active ${name} text meets AA contrast in the ${theme} theme`, async ({ page }) => {
      await useTheme(page, theme)
      await open(page, route, ready)
      // #1818: the Documentation link is on screen, so the check below covers it.
      await expect(page.getByRole('contentinfo').getByRole('link', { name: /^Documentation/ })).toBeVisible()
      const failures = await contrastFailures(page.locator('body'))
      expect(failures, describeFailures(failures)).toEqual([])
    })
  }

  test(`@active selected states use a quiet raised surface, not the primary or success colour, in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await open(page, '/teams/1?tab=roster', 'Teams')
    const accentHues = await themeAccentHues(page)
    expect(accentHues).toHaveLength(2)

    // The selected team card: a quiet tinted raised surface (warm stone / navy) with a Signal Orange border.
    const card = page.getByRole('button', { name: /Release crew/ }).first()
    await expect(card).toBeVisible()
    const cardBackground = await backgroundOf(card)
    expect(isQuietSurface(cardBackground, accentHues), `selected team card background ${cardBackground}`).toBe(true)
    const cardFailures = await contrastFailures(card)
    expect(cardFailures, describeFailures(cardFailures)).toEqual([])

    // The active navigation entry uses the same quiet raised surface.
    const activeNav = page.getByRole('navigation', { name: 'Main navigation' }).locator('a[aria-label][aria-current="page"]')
    await expect(activeNav).toHaveCount(1)
    const navBackground = await backgroundOf(activeNav)
    expect(isQuietSurface(navBackground, accentHues), `active navigation background ${navBackground}`).toBe(true)
  })

  test(`@active the full Teams page meets AA contrast in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await open(page, '/teams/1?tab=autonomy', 'Teams')
    // The watched repo cards are short since #536: a state badge and a Manage link.
    await expect(page.getByRole('link', { name: /^Manage / }).first()).toBeVisible()
    const failures = await contrastFailures(page.locator('body'))
    expect(failures, describeFailures(failures)).toEqual([])
  })
}
