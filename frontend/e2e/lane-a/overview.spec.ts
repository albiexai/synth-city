import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'
import { AS_ADMIN } from '../support/person'

// #508: the Overview answers the Director's three questions. In the idle
// state the page fits one viewport and states "idle and paused" once; with
// open Director actions, the first visible item is the action list; no empty
// section shows a filter message when no filter is set.
// Seed: Release crew has open Director actions (#101 attention, #102 review);
// Quiet team is idle and paused (autonomy off, scope intake disabled).
// Design reference: screens 01 (Needs you), 02 (Idle and paused), 21 (light).
// Active since #508.

test.use({ viewport: { width: 1440, height: 900 } })

test('@active with open Director actions, the first visible item is the action list', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  const first = page.locator('main').getByRole('heading').nth(1)
  await expect(first).toHaveText(/Needs you|Your actions|Do I need to act/i)
  await expect(first).toBeInViewport()
})

test('@active the idle state fits one viewport and says "idle and paused" once', async ({ page }) => {
  await page.goto('/?team_id=2')
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  await expect(page.locator('main').getByText(/idle and paused/i)).toHaveCount(1)
  const height = await page.evaluate(() => document.documentElement.scrollHeight)
  expect(height, 'the idle Overview fits 900 px').toBeLessThanOrEqual(900)
})

test('@active the idle Overview does not scroll inside the page', async ({ page }) => {
  await page.goto('/?team_id=2')
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  await expect(page.locator('main').getByText('Nothing needs you right now.')).toBeVisible()
  // The page scrolls inside <main>, so the document height proves nothing. Measure <main>.
  const { scroll, client } = await page.locator('main').evaluate(element => ({ scroll: element.scrollHeight, client: element.clientHeight }))
  expect(scroll, 'the idle Overview fits the main area').toBeLessThanOrEqual(client)
})

test('@active campaign progress shows campaign scope without an empty-filter prompt', async ({ page }) => {
  const summaryRead = await page.request.get('/api/v1/agent-teams/presets/1/summary', AS_ADMIN)
  expect(summaryRead.ok()).toBe(true)
  const summary = await summaryRead.json()
  await page.route('**/api/v1/agent-teams/presets/1/summary*', route => route.fulfill({
    json: {
      ...summary,
      campaign: {
        ...summary.campaign, campaign_status: 'active', backlog_state: 'available',
        done_count: 2, in_scope_count: 3, closed_without_delivery_count: 3,
        under_way_count: 0, attention_count: 0, queued_count: 0, not_started_count: 1,
        // The exact count agrees with the older fields, as a controller's answer does (#2683).
        counts: { done: 2, under_way: 0, attention: 0, held_or_queued: 0, not_started: 1, total: 3 },
        backlog_note: null, backlog_repositories: [], backlog_stale: false, uncertain_closed_count: 0,
      },
    },
  }))
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  await expect(page.getByText('2 of 3 done · 0 under way', { exact: true })).toBeVisible()
  await expect(page.getByText('3 closed without delivery', { exact: true })).toBeVisible()
  await page.waitForLoadState('networkidle').catch(() => undefined)
  await expect(page.locator('main')).not.toContainText(/(no|nothing) (items? )?(match|matches|matching) (the|this|these|your) filters?/i)
  await expect(page.locator('main')).not.toContainText(/reset filters to see/i)
})

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the Overview meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await page.goto('/')
    await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
    const failures = await contrastFailures(page.locator('main'))
    expect(failures, JSON.stringify(failures)).toEqual([])
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}

for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
  test(`@active the document stays fixed at the end of main at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport)
    const main = page.getByRole('main')
    const pages = [
      { path: '/', title: 'Overview', loaded: 'Teams at a glance' },
      { path: '/work', title: 'Work', loaded: 'Add the CSV export button' },
      { path: '/teams', title: 'Teams', loaded: 'Quiet team' },
    ]
    for (const { path, title, loaded } of pages) {
      await page.goto(path)
      await expect(main.getByRole('heading', { name: title, exact: true })).toBeVisible()
      await expect(main.getByText(loaded, { exact: false }).first()).toBeVisible()
      if (title === 'Overview') {
        await expect(main.locator('summary').filter({ hasText: /^Automation details$/ })).toBeVisible()
      }
      await expect(async () => {
        const layout = await main.evaluate(element => {
          element.scrollTop = element.scrollHeight
          window.scrollTo(0, document.documentElement.scrollHeight)
          return {
            documentHeight: document.documentElement.scrollHeight,
            documentScroll: window.scrollY,
            mainScroll: element.scrollTop,
            mainEnd: element.scrollHeight - element.clientHeight,
          }
        })
        expect(layout.documentHeight, title).toBe(viewport.height)
        expect(layout.documentScroll, title).toBe(0)
        expect(layout.mainScroll, title).toBeCloseTo(layout.mainEnd, 0)
        if (title === 'Overview') expect(layout.mainScroll).toBeGreaterThan(0)
      }).toPass({ timeout: 10_000 })
    }
  })
}

// #1799 (#1647 part 5): the status tiles leave no tile alone in a half row at 390 px (the odd last tile spans both columns), and at
// 1440 px all tiles share one row. The seed has five tiles. #2015: seven tiles (Split and Deferred above zero) must also share
// one row at 1440 px; the Overview answer is served with those two counts, because the seed has no such items.
test('@active the status tiles fill every row at 390 px and share one row at 1440 px', async ({ page }) => {
  const tiles = page.getByRole('link', { name: /^(Needs attention|In progress|Needs review|Queued|Finished|Split|Waiting|Deferred)\s*\d/ })
  const response = await page.request.get('/api/v1/factory/overview', AS_ADMIN)
  expect(response.ok()).toBe(true)
  const overview = await response.json()
  const overviewRead = /\/api\/v1\/factory\/overview(\?|$)/
  for (const { extra, count, narrow } of [
    { extra: {}, count: 5, narrow: [2, 2, 1] },
    { extra: { split: 2, deferred: 14 }, count: 7, narrow: [2, 2, 2, 1] },
  ]) {
    const answer = { ...overview, counts: { ...overview.counts, ...extra } }
    await page.route(overviewRead, route => route.fulfill({ json: answer }))
    for (const [width, height] of [[390, 844], [1440, 900]]) {
      await page.setViewportSize({ width, height })
      await page.goto('/')
      await expect(tiles).toHaveCount(count)
      const { rows, gridRight } = await tiles.evaluateAll(elements => {
        const boxes = elements.map(element => element.getBoundingClientRect())
        const grid = elements[0].parentElement!.getBoundingClientRect()
        const rows = [...new Set(boxes.map(box => Math.round(box.y)))].map(y => boxes.filter(box => Math.round(box.y) === y))
        return { rows: rows.map(row => ({ count: row.length, right: Math.round(Math.max(...row.map(box => box.right))) })), gridRight: Math.round(grid.right) }
      })
      for (const row of rows) expect(row.right, `a row of ${count} tiles at ${width} px ends at the grid edge`).toBe(gridRight)
      if (width === 1440) expect(rows.map(row => row.count), `one row of ${count} at 1440 px`).toEqual([count])
      else expect(rows.map(row => row.count), `${count} tiles at 390 px, the last one wide`).toEqual(narrow)
    }
    await page.unroute(overviewRead)
  }
})
