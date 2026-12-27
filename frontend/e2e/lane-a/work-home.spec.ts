import type { Page, Request } from '@playwright/test'
import { attachGuard, expect, test } from '../support/guard'
import { AS_ADMIN } from '../support/person'
import { localTimeText, seedAgo } from '../support/time'

// #533: the Work item page is the single home of a work item. Item actions
// (retry, recovery, remedies) exist only there; other screens link to Work
// with a filter instead of listing work items in full; one item shows the
// same status words and the same time on every screen.
// Design reference: screens 03-05.
// @active since #533 merged into release/v3.1 (PR #615).

const ITEM_ACTIONS = /^(Retry|Retry issue|Recover|Resume attempt|Escalate attempt|Authorize retry)\b/i

test('@active item actions exist only on the Work item page', async ({ page }) => {
  await page.goto('/work/1')
  await expect(page.getByRole('heading', { name: /#101/ }).first()).toBeVisible()
  await expect(page.locator('main').getByRole('button', { name: ITEM_ACTIONS }).first()).toBeVisible()
  for (const route of ['/', '/teams/1?tab=autonomy', '/repositories/1']) {
    await page.goto(route)
    await expect(page.locator('main')).toBeVisible()
    await page.waitForLoadState('networkidle').catch(() => undefined)
    await expect(page.locator('main').getByRole('button', { name: ITEM_ACTIONS }), `no item action on ${route}`).toHaveCount(0)
  }
})

// These GET projections use the controller's shared heavy-read admission.
const HEAVY_PROJECTION = /^\/api\/v1\/(?:factory\/(?:overview|work-items(?:\/\d+)?|campaigns(?:\/\d+\/health)?)|agent-teams\/presets\/\d+\/human-actions)$/

// networkidle belongs to a document load; it does not wait for each sidebar
// navigation in the same document. Observe request completion across the whole
// browser context, including the second tab, without suppressing any response.
function trackPageReads(page: Page) {
  const context = page.context()
  const pending = new Set<Request>()
  const peaks: { visit: string; peak: number }[] = []
  let lastActivity = performance.now()
  let peak = 0
  context.on('request', request => {
    if (request.method() !== 'GET' || !new URL(request.url()).pathname.startsWith('/api/v1/')) return
    pending.add(request)
    lastActivity = performance.now()
    const heavy = [...pending].filter(read => HEAVY_PROJECTION.test(new URL(read.url()).pathname)).length
    peak = Math.max(peak, heavy)
  })
  const finished = (request: Request) => {
    if (pending.delete(request)) lastActivity = performance.now()
  }
  context.on('requestfinished', finished)
  context.on('requestfailed', finished)

  const settle = async (visit: string) => {
    // Require a quiet interval after both the UI assertion and the last read.
    // This lets dependent reads triggered by rendering join the same visit.
    const started = performance.now()
    await expect.poll(() => pending.size === 0 && performance.now() - Math.max(started, lastActivity) >= 500, {
      message: `page reads settle: ${visit}`,
      intervals: [100],
    }).toBe(true)
    // The isolated instance uses the default pool of three producers. Browser
    // requests also include cache hits, so this is a conservative upper bound.
    expect(peak, `concurrent heavy reads: ${visit}`).toBeLessThanOrEqual(3)
    peaks.push({ visit, peak })
    peak = 0
  }
  return { settle, peaks }
}

test('@active other screens link to Work with a filter instead of listing work in full', async ({ page, guard }, testInfo) => {
  const reads = trackPageReads(page)
  // Teams and the repository page list no work items; they link to Work with a filter.
  for (const route of ['/teams/1?tab=autonomy', '/repositories/1']) {
    await page.goto(route)
    await expect(page.locator('main')).toBeVisible()
    await expect(page.locator('main a[href^="/work?"]').first(), `a filtered Work link on ${route}`).toBeVisible()
    await reads.settle(route)
    await expect(page.locator('main table'), `no work table on ${route}`).toHaveCount(0)
  }
  // The Overview lists no work table since #1647 part 3b. If it shows a preview again, that one links to the full, filtered list.
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  await reads.settle('Overview')
  for (const table of await page.locator('main table').all()) {
    const section = table.locator('xpath=ancestor::section[1]')
    await expect(section.locator('a[href^="/work?"]').first(), 'a "View all" link to filtered Work').toBeVisible()
  }

  // #1938: Work keeps its filters for the tab when you return through the sidebar. The seed has no split items,
  // so the Overview answers with two; the tile is the way into the filter.
  const overviewRead = await page.request.get('/api/v1/factory/overview', AS_ADMIN)
  expect(overviewRead.ok()).toBe(true)
  const overview = await overviewRead.json()
  overview.counts = { ...overview.counts, split: 2 }
  await page.route(/\/api\/v1\/factory\/overview(\?|$)/, route => route.fulfill({ json: overview }))
  const sidebar = page.getByRole('navigation', { name: 'Main navigation' })
  const chip = (name: RegExp) => page.locator('main').getByRole('button', { name })
  const workReady = async (current: Page, visit: string) => {
    // The heading and chips render before the Work list finishes its read.
    await expect(current.getByRole('button', { name: 'Refresh from start', exact: true })).toBeVisible()
    await reads.settle(visit)
  }
  const throughTheSidebar = async () => {
    await sidebar.getByRole('link', { name: 'Teams' }).click()
    await expect(page).toHaveURL(/\/teams/)
    await expect(page.getByRole('button', { name: 'Plan launch', exact: true })).toBeVisible()
    await reads.settle('Teams via sidebar')
    await sidebar.getByRole('link', { name: 'Work' }).click()
    await expect(page.getByRole('heading', { name: 'Work', exact: true })).toBeVisible()
    await workReady(page, 'Work via sidebar')
  }
  await page.goto('/')
  const splitTile = page.locator('main').getByRole('link', { name: /^Split/ })
  await expect(splitTile).toBeVisible()
  await reads.settle('Overview with Split tile')
  await splitTile.click()
  await expect(page).toHaveURL(/\/work\?category=split$/)
  await expect(chip(/^Split/)).toHaveAttribute('aria-pressed', 'true')
  await workReady(page, 'Work from Split tile')
  await throughTheSidebar()
  await expect(page, 'the Split filter is restored into the URL').toHaveURL(/\/work\?category=split$/)
  await expect(chip(/^Split/)).toHaveAttribute('aria-pressed', 'true')

  // #2014: the sidebar link on filtered Work is a visit to plain Work, not a reset. The filter stays.
  await sidebar.getByRole('link', { name: 'Work' }).click()
  await expect(page, 'the sidebar link keeps the Split filter').toHaveURL(/\/work\?category=split$/)
  await expect(chip(/^Split/)).toHaveAttribute('aria-pressed', 'true')
  await workReady(page, 'Work sidebar revisit')

  // A link with explicit filters wins and becomes the remembered set.
  await page.goto('/work?category=finished')
  await workReady(page, 'Work with Finished filter')
  await throughTheSidebar()
  await expect(page).toHaveURL(/\/work\?category=finished$/)
  await expect(chip(/^Finished/)).toHaveAttribute('aria-pressed', 'true')

  // Removing the last filter (the Active chip) is a deliberate clear: the remembered set goes too.
  await chip(/^Active/).click()
  await expect(page).toHaveURL(/\/work$/)
  await workReady(page, 'Work with Active filter')
  await throughTheSidebar()
  await expect(page).toHaveURL(/\/work$/)
  await expect(chip(/^Active/)).toHaveAttribute('aria-pressed', 'true')
  await page.goto('/work?category=finished')
  await workReady(page, 'Work before opening another tab')

  // A new tab starts with the default view: nothing is shared between tabs.
  const other = await page.context().newPage()
  await attachGuard(other, guard)
  await other.goto('/work')
  await expect(other.locator('main').getByRole('button', { name: /^Active/ })).toHaveAttribute('aria-pressed', 'true')
  expect(new URL(other.url()).search).toBe('')
  await workReady(other, 'Work in a fresh tab')
  await other.close()
  await reads.settle('Return to original tab')

  // Reset filters forgets them: the default view is back after another page.
  await page.getByRole('link', { name: 'Reset filters' }).click()
  await expect(page).toHaveURL(/\/work$/)
  await workReady(page, 'Work after resetting filters')
  await throughTheSidebar()
  await expect(page).toHaveURL(/\/work$/)
  await expect(chip(/^Active/)).toHaveAttribute('aria-pressed', 'true')
  await testInfo.attach('heavy-read-concurrency', { body: JSON.stringify(reads.peaks), contentType: 'application/json' })
})

async function statusAndTime(page: Page, route: string): Promise<{ status: string; time: string | null }> {
  await page.goto(route)
  const scope = page.locator(route.startsWith('/work/') ? 'main' : 'main [data-work-table]')
  const title = scope.getByText('Fix the settings page layout').first()
  await expect(title).toBeVisible()
  const block = title.locator('xpath=ancestor::*[self::tr or self::li or self::article or self::main or contains(@class,"border")][1]')
  const text = (await block.innerText()).replace(/\s+/g, ' ')
  const status = /\b(Needs review|Ready for human review|Waiting for review)\b/.exec(text)?.[1] ?? ''
  return { status, time: localTimeText(text, seedAgo({ hours: 1 })) }
}

test('@active one item shows the same status words and time on every screen that shows it', async ({ page }) => {
  const views = {
    work: await statusAndTime(page, '/work'),
    item: await statusAndTime(page, '/work/2'),
  }
  const statuses = new Set(Object.values(views).map(view => view.status))
  expect(statuses.size, `status words: ${JSON.stringify(views)}`).toBe(1)
  expect([...statuses][0]).not.toBe('')
  const times = new Set(Object.values(views).map(view => view.time))
  expect(times.size, `times: ${JSON.stringify(views)}`).toBe(1)
})
