import type { Page } from '@playwright/test'
import { expect, test } from '../support/guard'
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

test('@active other screens link to Work with a filter instead of listing work in full', async ({ page }) => {
  // Teams and the repository page list no work items; they link to Work with a filter.
  for (const route of ['/teams/1?tab=autonomy', '/repositories/1']) {
    await page.goto(route)
    await expect(page.locator('main')).toBeVisible()
    await page.waitForLoadState('networkidle').catch(() => undefined)
    await expect(page.locator('main table'), `no work table on ${route}`).toHaveCount(0)
    await expect(page.locator('main a[href^="/work?"]').first(), `a filtered Work link on ${route}`).toBeVisible()
  }
  // The Overview lists no work table since #1647 part 3b. If it shows a preview again, that one links to the full, filtered list.
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
  await page.waitForLoadState('networkidle').catch(() => undefined)
  for (const table of await page.locator('main table').all()) {
    const section = table.locator('xpath=ancestor::section[1]')
    await expect(section.locator('a[href^="/work?"]').first(), 'a "View all" link to filtered Work').toBeVisible()
  }

  // #1938: Work keeps its filters for the tab when you return through the sidebar. The seed has no split items,
  // so the Overview answers with two; the tile is the way into the filter.
  const overview = await (await page.request.get('/api/v1/factory/overview')).json()
  overview.counts = { ...overview.counts, split: 2 }
  await page.route(/\/api\/v1\/factory\/overview(\?|$)/, route => route.fulfill({ json: overview }))
  const sidebar = page.getByRole('navigation', { name: 'Main navigation' })
  const chip = (name: RegExp) => page.locator('main').getByRole('button', { name })
  const throughTheSidebar = async () => {
    await sidebar.getByRole('link', { name: 'Teams' }).click()
    await expect(page).toHaveURL(/\/teams/)
    await sidebar.getByRole('link', { name: 'Work' }).click()
    await expect(page.getByRole('heading', { name: 'Work', exact: true })).toBeVisible()
  }
  await page.goto('/')
  await page.locator('main').getByRole('link', { name: /^Split/ }).click()
  await expect(page).toHaveURL(/\/work\?category=split$/)
  await expect(chip(/^Split/)).toHaveAttribute('aria-pressed', 'true')
  await throughTheSidebar()
  await expect(page, 'the Split filter is restored into the URL').toHaveURL(/\/work\?category=split$/)
  await expect(chip(/^Split/)).toHaveAttribute('aria-pressed', 'true')

  // #2014: the sidebar link on filtered Work is a visit to plain Work, not a reset. The filter stays.
  await sidebar.getByRole('link', { name: 'Work' }).click()
  await expect(page, 'the sidebar link keeps the Split filter').toHaveURL(/\/work\?category=split$/)
  await expect(chip(/^Split/)).toHaveAttribute('aria-pressed', 'true')

  // A link with explicit filters wins and becomes the remembered set.
  await page.goto('/work?category=finished')
  await throughTheSidebar()
  await expect(page).toHaveURL(/\/work\?category=finished$/)
  await expect(chip(/^Finished/)).toHaveAttribute('aria-pressed', 'true')

  // Removing the last filter (the Active chip) is a deliberate clear: the remembered set goes too.
  await chip(/^Active/).click()
  await expect(page).toHaveURL(/\/work$/)
  await throughTheSidebar()
  await expect(page).toHaveURL(/\/work$/)
  await expect(chip(/^Active/)).toHaveAttribute('aria-pressed', 'true')
  await page.goto('/work?category=finished')

  // A new tab starts with the default view: nothing is shared between tabs.
  const other = await page.context().newPage()
  await other.goto('/work')
  await expect(other.locator('main').getByRole('button', { name: /^Active/ })).toHaveAttribute('aria-pressed', 'true')
  expect(new URL(other.url()).search).toBe('')
  await other.close()

  // Reset filters forgets them: the default view is back after another page.
  await page.getByRole('link', { name: 'Reset filters' }).click()
  await expect(page).toHaveURL(/\/work$/)
  await throughTheSidebar()
  await expect(page).toHaveURL(/\/work$/)
  await expect(chip(/^Active/)).toHaveAttribute('aria-pressed', 'true')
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
