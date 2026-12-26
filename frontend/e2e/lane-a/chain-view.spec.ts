import type { Locator, Page } from '@playwright/test'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'

// #3154, #2715: the chain view on the seed's "Chain crew" (seed_chain): 60 issues in five lanes. #159 and #160 wait
// for each other, so 58 are placed. #90 and #91 hold from outside. #147 has two states. #116 has a merged pull request.
// The first four columns and #128 are delivered. All numbers are read from the real page.

const PLACED = 58
const DELIVERED = 21

const graph = (page: Page) => page.getByRole('group', { name: 'Chain graph' })
const station = (page: Page, number: number) => graph(page).locator(`button[data-item="${number}"]`)
const stations = (page: Page) => graph(page).locator('button[data-item]')
const details = (page: Page) => page.getByRole('complementary', { name: 'Selected issue' })
const hide = (page: Page) => page.getByRole('button', { name: 'Hide delivered' })
const scrolled = (page: Page) => graph(page).evaluate(box => [box.scrollLeft, window.scrollY])
/** How far a station is from the left side of the graph's box. */
const fromLeft = (page: Page, number: number) => station(page, number).evaluate(each =>
  Math.round(each.getBoundingClientRect().left - each.closest('[role="group"]')!.getBoundingClientRect().left))

async function open(page: Page) {
  await page.goto('/work?team_id=6&view=chain')
  await page.getByRole('button', { name: 'example-org/chain-shop' }).click()
  await expect(stations(page)).toHaveCount(PLACED)
}

/** Each pair of places that cover each other. */
const covered = (box: Locator) => box.evaluate(element => {
  const places = [...element.querySelectorAll<HTMLElement>('button[data-item], [aria-label^="Outside blocker"]')]
    .map(each => ({ name: each.textContent, rect: each.getBoundingClientRect() }))
  return places.flatMap((a, index) => places.slice(index + 1)
    .filter(b => a.rect.left < b.rect.right && b.rect.left < a.rect.right && a.rect.top < b.rect.bottom
      && b.rect.top < a.rect.bottom)
    .map(b => `${a.name} / ${b.name}`))
})

const pageOverflow = (page: Page) => page.evaluate(() =>
  document.documentElement.scrollWidth - document.documentElement.clientWidth)

for (const width of [390, 1440]) {
  for (const theme of ['light', 'dark'] as Theme[]) {
    test.describe(`${width} px, ${theme}`, () => {
      test.use({ viewport: { width, height: 844 } })

      test(`@active the chain opens, fits and folds at ${width} px in the ${theme} theme`, async ({ page }) => {
        await useTheme(page, theme)
        await page.emulateMedia({ reducedMotion: 'reduce' })
        await open(page)
        const box = graph(page)

        // It opens at the first unfinished issue, with a part of the column before it in view.
        await expect.poll(() => fromLeft(page, 121)).toBe(77)
        expect(await covered(box)).toEqual([])
        const lefts = await box.evaluate(element => ({
          outside: [...element.querySelectorAll('[aria-label^="Outside blocker"]')].map(each => each.getBoundingClientRect().right),
          stations: [...element.querySelectorAll('button[data-item]')].map(each => each.getBoundingClientRect().left),
        }))
        expect(lefts.outside).toHaveLength(2)
        expect(Math.max(...lefts.outside)).toBeLessThan(Math.min(...lefts.stations))
        const strokes = await box.evaluate(element => {
          const widths = (selector: string) => [...element.querySelectorAll(selector)]
            .map(each => parseFloat(getComputedStyle(each).strokeWidth))
          return { thick: widths('path.chain-longest'), thin: widths('path[data-link]:not(.chain-longest)') }
        })
        expect(Math.min(...strokes.thick)).toBeGreaterThan(Math.max(...strokes.thin))

        // The graph scrolls sideways in its own box. The page, the strip and the problems stay.
        const strip = page.getByRole('region', { name: 'Longest remaining chain' })
        const problems = page.getByText('#159 and #160 wait for each other')
        const before = [await strip.boundingBox(), await problems.boundingBox()]
        expect(await box.evaluate(element => element.scrollWidth - element.clientWidth)).toBeGreaterThan(0)
        await box.evaluate(element => { element.scrollLeft = 300 })
        expect([await strip.boundingBox(), await problems.boundingBox()]).toEqual(before)
        expect(await pageOverflow(page)).toBeLessThanOrEqual(0)
        expect(await contrastFailures(page.locator('main'))).toEqual([])

        // Fold by keyboard: the graph opens again, links pass through with a number, and the longest chain stays.
        const longest = await strip.innerText()
        await hide(page).focus()
        await page.keyboard.press('Enter')
        await expect(hide(page)).toHaveAttribute('aria-pressed', 'true')
        expect(await page.evaluate(() => document.getAnimations().length)).toBe(0)
        await expect(stations(page)).toHaveCount(PLACED - DELIVERED)
        await expect(box.locator('[data-passed="123-133"]')).toHaveText('1')
        await expect.poll(async () => (await scrolled(page))[0]).toBe(0)
        expect(await covered(box)).toEqual([])
        expect(await strip.innerText()).toBe(longest)
        expect(await pageOverflow(page)).toBeLessThanOrEqual(0)
        await page.keyboard.press('Space')
        await expect(stations(page)).toHaveCount(PLACED)
        await expect.poll(() => fromLeft(page, 121)).toBe(77)

        await page.getByRole('combobox', { name: 'Repository' }).selectOption({ label: 'example-org/chain-docs' })
        await expect(stations(page)).toHaveCount(2)
      })

      test(`@active the chain selects and shows details by keyboard at ${width} px in the ${theme} theme`, async ({ page }) => {
        await useTheme(page, theme)
        await open(page)
        await hide(page).focus()
        await page.keyboard.press('Tab')
        await expect(station(page, 121)).toBeFocused()

        // Selecting and closing do not move the graph or the page.
        const place = await scrolled(page)
        await page.keyboard.press('Enter')
        await expect(station(page, 121)).toHaveAttribute('aria-pressed', 'true')
        expect(await scrolled(page)).toEqual(place)
        const panel = (await details(page).boundingBox())!
        if (width === 390) {
          expect([panel.x, panel.width, Math.round(panel.y + panel.height)]).toEqual([0, 390, 844])
        } else {
          expect(panel.x).toBeGreaterThan((await graph(page).boundingBox())!.x + (await graph(page).boundingBox())!.width - 1)
        }
        expect(await pageOverflow(page)).toBeLessThanOrEqual(0)
        expect(await contrastFailures(details(page))).toEqual([])
        await page.keyboard.press('Escape')
        await expect(details(page)).toHaveCount(0)
        expect(await scrolled(page)).toEqual(place)

        // Arrow keys move on: #147 has two states and no pull request.
        for (const [key, number] of [['ArrowDown', 122], ['ArrowUp', 121], ['ArrowRight', 126]] as const) {
          await page.keyboard.press(key)
          await expect(station(page, number)).toBeFocused()
        }
        await station(page, 147).focus()
        await page.keyboard.press('Enter')
        await expect(details(page)).toContainText('Blocked')
        await expect(details(page)).toContainText('Label missing')
        await expect(details(page).getByText('Pull request')).toHaveCount(0)

        await station(page, 116).focus()
        const beside = await scrolled(page)
        await page.keyboard.press('Enter')
        await expect(details(page).getByRole('link', { name: '#171 · Merged' })).toBeVisible()
        expect(await scrolled(page)).toEqual(beside)
      })
    })
  }
}
