import type { Page, Route } from '@playwright/test'
import { expect, test } from '../support/guard'

// #1823 (#1579 part 7a): the empty, loading and error states of the Overview, Work and the item page, at desktop and
// phone widths. Each screen shows its main read through ReadStatus: "Loading…" until the first answer, and after a
// failed read an alert with the server's message and "Retrying…" (the retry waits 30 s, longer than a step). The item
// page has no empty list; its empty case is a missing item, which says "does not exist" with the way back to Work.
// Partial data and the large dataset are #1824.

const VIEWPORTS = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'phone', width: 390, height: 844 },
] as const

const SCREENS = [
  {
    name: 'Overview', route: '/', read: /\/api\/v1\/factory\/overview(\?|$)/,
    loading: { name: 'Overview', exact: true },
    // A section that only renders with the data.
    data: (page: Page) => page.getByRole('heading', { name: 'Repositories', exact: true }),
  },
  {
    name: 'Work', route: '/work', read: /\/api\/v1\/factory\/work-items\?(.*&)?category=open(&|$)/,
    loading: { name: 'Work', exact: true },
    data: (page: Page) => page.locator('[data-work-table]'),
  },
  {
    // Item 1 is #101, a dispatched item.
    name: 'Work item', route: '/work/1', read: /\/api\/v1\/factory\/work-items\/1(\?|$)/,
    loading: { name: 'Work item', exact: true },
    data: (page: Page) => page.getByRole('heading', { name: /#101/ }),
  },
] as const

/**
 * Nothing needs a sideways scroll: neither the page nor main#main-content, which MainLayout makes its own scroller
 * (overflow-y-auto inside an overflow-hidden frame), so wide content scrolls inside main and never widens the page.
 * A missing main fails the check.
 */
async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => {
    const main = document.getElementById('main-content')
    return {
      page: document.documentElement.scrollWidth - window.innerWidth,
      main: main ? main.scrollWidth - main.clientWidth : Number.NaN,
    }
  })
  expect(overflow.page, 'horizontal page overflow in px').toBeLessThanOrEqual(0)
  expect(overflow.main, 'horizontal overflow inside main#main-content in px').toBeLessThanOrEqual(0)
}

/** Each screen at each width, as one step. A step ends with unrouteAll({ behavior: 'wait' }), so a handler still
 * answering a poll finishes before the next page loads (the guard adds no routes of its own). */
async function atEachWidth(page: Page, screen: string, exercise: () => Promise<void>): Promise<void> {
  for (const { name, width, height } of VIEWPORTS) {
    await test.step(`${screen}, ${name} (${width}px)`, async () => {
      await page.setViewportSize({ width, height })
      await exercise()
    })
  }
}

test('@active each main screen says Loading… until its first answer, then shows the data', async ({ page }) => {
  for (const screen of SCREENS) {
    await atEachWidth(page, screen.name, async () => {
      let release!: () => void
      const held = new Promise<void>(resolve => { release = resolve })
      let arrived!: () => void
      const requested = new Promise<void>(resolve => { arrived = resolve })
      const hold = async (route: Route) => { arrived(); await held; await route.continue() }
      await page.route(screen.read, hold)
      await page.goto(screen.route)
      await requested
      await expect(page.getByRole('heading', screen.loading).first()).toBeVisible()
      await expect(page.locator('main').getByText('Loading…', { exact: true })).toBeVisible()
      await expect(screen.data(page)).toHaveCount(0)
      await expectNoSidewaysScroll(page)
      release()
      await expect(screen.data(page).first()).toBeVisible()
      await expect(page.locator('main').getByText('Loading…', { exact: true })).toHaveCount(0)
      await page.unrouteAll({ behavior: 'wait' })
    })
  }
})

test('@active a failed main read shows the server message and Retrying…, and no stale data', async ({ page, guard }) => {
  for (const screen of SCREENS) {
    guard.expectStatus('GET', screen.read, 503)
    await atEachWidth(page, screen.name, async () => {
      const message = `${screen.name} read unavailable`
      const fail = (route: Route) => route.fulfill({ status: 503, json: { detail: { code: 'e2e_unavailable', message } } })
      await page.route(screen.read, fail)
      const failed = page.waitForResponse(response => screen.read.test(response.url()) && response.status() === 503)
      await page.goto(screen.route)
      await failed
      await expect(page.locator('main').getByRole('alert').filter({ hasText: `${message} (e2e_unavailable)` })).toBeVisible()
      await expect(page.locator('main').getByText('Retrying…', { exact: true })).toBeVisible()
      await expect(screen.data(page)).toHaveCount(0)
      // The Overview keeps its Refresh control while the read fails.
      if (screen.name === 'Overview') await expect(page.getByRole('button', { name: 'Refresh', exact: true })).toBeVisible()
      await expectNoSidewaysScroll(page)
      await page.unrouteAll({ behavior: 'wait' })
    })
  }
})

/**
 * A handler that answers with the real answer of `path`, read once before the page loads and changed by `edit`.
 * Reading it up front means no handler waits on a fetch: the Overview cancels its active-work reads when that
 * section goes away, and a cancelled read has nothing left to answer.
 */
async function emptied(page: Page, path: string, edit: (body: Record<string, unknown>) => void) {
  const response = await page.request.get(path)
  expect(response.ok(), `GET ${path}`).toBe(true)
  const body = await response.json() as Record<string, unknown>
  edit(body)
  return async (route: Route) => {
    try {
      await route.fulfill({ json: body })
    } catch (error) {
      if (!/Route is already handled/.test(String(error))) throw error
    }
  }
}

const NO_WORK = (body: Record<string, unknown>) => {
  Object.assign(body, { items: [], total: 0, has_more: false, next_cursor: null })
}

test('@active an empty factory says so on the Overview and the Work list, and a missing item says so, each with a way on', async ({ page, guard }) => {
  const [overview, work] = SCREENS
  // The Overview with no repositories, no teams and no work.
  const overviewRoutes: [RegExp, (route: Route) => Promise<void>][] = [
    [overview.read, await emptied(page, '/api/v1/factory/overview', body => {
      const automation = body.automation as Record<string, unknown>
      for (const key of ['configured_scopes', 'enabled_scopes', 'paused_scopes', 'intake_eligible_scopes',
        'intake_blocked_scopes', 'intake_unknown_scopes', 'stale_scopes', 'never_polled_scopes']) automation[key] = 0
      const counts = body.counts as Record<string, number>
      for (const key of Object.keys(counts)) counts[key] = 0
    })],
    [/\/api\/v1\/agent-teams\/presets$/, await emptied(page, '/api/v1/agent-teams/presets', body => { body.presets = [] })],
    [/\/api\/v1\/factory\/work-items\?/, await emptied(page, '/api/v1/factory/work-items?category=active&limit=8', NO_WORK)],
  ]
  await atEachWidth(page, overview.name, async () => {
    for (const [pattern, handler] of overviewRoutes) await page.route(pattern, handler)
    await page.goto(overview.route)
    await expect(page.getByRole('heading', { name: 'No watched repositories yet', exact: true })).toBeVisible()
    await expect(page.getByRole('link', { name: 'Add a repository', exact: true })).toHaveAttribute('href', '/repositories/new')
    await expect(page.locator('main').getByText('Nothing needs you right now.', { exact: true })).toBeVisible()
    await expect(page.locator('main').getByText('No teams to show.', { exact: true })).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  const noWork = await emptied(page, '/api/v1/factory/work-items?category=open', NO_WORK)
  await atEachWidth(page, work.name, async () => {
    await page.route(work.read, noWork)
    await page.goto(work.route)
    await expect(page.locator('main').getByText(/^No work matches these filters\. Clear filters to inspect the whole\s+factory\.$/)).toBeVisible()
    await expect(page.locator('main').getByText(/0 loaded \/ 0 matching/)).toBeVisible()
    await expect(work.data(page)).toHaveCount(0)
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // The item page has no empty list: an item that is not there says so once, with the way back to Work.
  const missing = /\/api\/v1\/factory\/work-items\/99999$/
  guard.expectStatus('GET', missing, 404)
  // One load, then a resize: the guard fails a repeated request after a 4xx, and a 4xx read is not retried.
  let loaded = false
  await atEachWidth(page, 'Missing work item', async () => {
    if (!loaded) {
      const answered = page.waitForResponse(response => missing.test(response.url()) && response.status() === 404)
      await page.goto('/work/99999')
      await answered
      loaded = true
    }
    const main = page.locator('main')
    await expect(main.getByText('This work item does not exist.', { exact: true })).toHaveCount(1)
    await expect(main.getByRole('link', { name: 'Back to Work', exact: true })).toHaveAttribute('href', '/work')
    await expect(main.getByRole('heading', { name: /#\d+/ })).toHaveCount(0)
    await expect(main).not.toContainText(/404|resource_not_found/)
    await expectNoSidewaysScroll(page)
  })
})
