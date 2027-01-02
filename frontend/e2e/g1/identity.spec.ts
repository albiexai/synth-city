import type { Page } from '@playwright/test'
import { expect, test } from '../support/guard'

// #509: a default installation never shows a red identity, and the tab title
// is "Claude Deck" unless a name is configured. The E2E instance sets no
// instance name (no SYNTH_CITY_INSTANCE_NAME), so it is a default installation.
// @active since #509 merged into release/v3.1 (PR #579).

/**
 * True when an sRGB colour is red-dominant (an alarm colour). A default installation can be pink, so pink is not red:
 * it has much more blue than green. Red, rose, orange and `destructive` do not.
 */
function isRed([r, g, b, a]: number[]): boolean {
  return a > 0 && r >= 150 && r - Math.max(g, b) >= 80 && b - g < 70
}

/** What is red in the header. #3242: only the orange initials of the signed-in person are left out. */
async function redInHeader(page: Page) {
  const header = page.locator('header').first()
  // Both arrive after the header, each with its own request.
  await expect(header.getByRole('group', { name: /^Albiex Synth City instance: / })).toBeVisible()
  const initials = header.getByRole('group', { name: 'Signed in as e2e-admin, admin' }).locator('> span[aria-hidden="true"]')
  await expect(initials).toHaveText('EA')
  const colours = await header.evaluate((root, person) => {
    // The browser answers in rgb, oklch or oklab. One canvas pixel makes sRGB of each.
    const pixel = document.createElement('canvas').getContext('2d')!
    const srgb = (colour: string) => {
      pixel.clearRect(0, 0, 1, 1)
      pixel.fillStyle = colour
      pixel.fillRect(0, 0, 1, 1)
      return [...pixel.getImageData(0, 0, 1, 1).data]
    }
    return [root, ...root.querySelectorAll('*')].filter(element => element !== person).flatMap(element => {
      const style = getComputedStyle(element)
      const box = element.getBoundingClientRect()
      if (box.width === 0 || box.height === 0) return []
      return [style.color, style.backgroundColor, style.borderTopColor, style.borderRightColor, style.borderBottomColor,
        style.borderLeftColor].map(colour => ({
        colour, srgb: srgb(colour), element: `${element.tagName.toLowerCase()} "${(element.textContent ?? '').trim().slice(0, 30)}"`,
      }))
    })
  }, await initials.elementHandle())
  return colours.filter(({ srgb }) => isRed(srgb))
}

for (const route of ['/', '/work', '/teams']) {
  test(`@active ${route} shows no red identity on a default installation`, async ({ page }) => {
    await page.goto(route)
    const red = await redInHeader(page)
    expect(red, JSON.stringify(red)).toEqual([])
  })
}

async function setAccent(page: Page, accent: string): Promise<void> {
  await page.route('**/api/v1/status', async route => {
    const response = await route.fetch()
    const status = await response.json()
    await route.fulfill({ response, json: { ...status, instance: { ...status.instance, accent } } })
  })
}

test('@active the check finds a red installation', async ({ page }) => {
  await setAccent(page, 'red')
  await page.goto('/')
  const tags = (await redInHeader(page)).map(({ element }) => element.split(' ')[0])
  // The top border of the header, the badge with the name, and its dot.
  expect(tags).toEqual(expect.arrayContaining(['header', 'div', 'span']))
})

test('@active the check allows a pink installation', async ({ page }) => {
  await setAccent(page, 'pink')
  await page.goto('/')
  const red = await redInHeader(page)
  expect(red, JSON.stringify(red)).toEqual([])
})

test('@active the tab title is "Albiex Synth City" on a default installation', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  await expect(page).toHaveTitle('Albiex Synth City')
})
