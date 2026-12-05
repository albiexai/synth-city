import type { WorkListResponse } from '../../src/types/factory'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'

// #511: compact the Work list and default it to active work. At 1440 × 900,
// at least 12 rows are visible; no finished row shows a waiting message.
// "Active work" means every item that is not finished: the backend `open`
// category, the default chip "Active".
// The seed has 5 items, so the journey measures the row height: the rows that
// fit below the list top must be at least 12.
// Design reference: screen 03 (Work list).
// @active: these journeys must pass (#511).

test.use({ viewport: { width: 1440, height: 900 } })

const ROW = 'main table tbody tr, main [role="row"]:not(:has([role="columnheader"]))'

test('@active at 1440 × 900 the list has room for at least 12 rows', async ({ page }) => {
  await page.goto('/work')
  await expect(page.getByRole('heading', { name: 'Work', exact: true })).toBeVisible()
  const first = await page.locator(ROW).first().boundingBox()
  expect(first, 'a first row').not.toBeNull()
  const rowsThatFit = Math.floor((900 - (first?.y ?? 0)) / (first?.height ?? 900))
  expect(rowsThatFit, `row height ${first?.height}px at y=${first?.y}`).toBeGreaterThanOrEqual(12)
})

test('@active the list defaults to active work, chosen by the "Active" chip', async ({ page }) => {
  test.setTimeout(60_000)
  await page.goto('/work')
  const active = page.locator('main').getByRole('button', { name: /^Active\b/ }).or(page.locator('main').getByRole('tab', { name: /^Active\b/ }))
  await expect(active.first()).toBeVisible()
  const chosen = await active.first().evaluate(element =>
    element.getAttribute('aria-pressed') === 'true' || element.getAttribute('aria-selected') === 'true')
  expect(chosen, 'the "Active" chip is chosen by default').toBe(true)
  // Every unfinished item is listed; the merged item #104 is not.
  for (const title of ['Add the CSV export button', 'Fix the settings page layout', 'Document the import format', 'Add keyboard shortcuts']) {
    await expect(page.locator(ROW).filter({ hasText: title })).toHaveCount(1)
  }
  await expect(page.locator(ROW).filter({ hasText: 'Rename the sync command' })).toHaveCount(0)

  const response = await page.request.get('/api/v1/factory/work-items?category=all')
  expect(response.ok()).toBe(true)
  const baseline: WorkListResponse = await response.json()
  const team = baseline.items[0].team
  const campaign = { id: 51, team, status: 'active', selector: 'milestone:release-demo' }
  await page.route(url => url.pathname.endsWith('/factory/campaigns') &&
    url.searchParams.get('team_id') === String(team.id), route => route.fulfill({ json: { campaigns: [campaign] } }))
  await page.route(url => url.pathname.endsWith('/factory/work-items') &&
    url.searchParams.get('team_id') === String(team.id), route => {
    const scoped = new URL(route.request().url()).searchParams.get('campaign_id') === String(campaign.id)
    const total = scoped ? 3 : 13
    return route.fulfill({ json: {
      ...baseline, total, has_more: false, next_cursor: null,
      campaign: scoped ? { id: campaign.id, selector: campaign.selector, in_scope: total, done: 2 } : undefined,
      items: Array.from({ length: total }, (_, i) => {
        const row = baseline.items[i % baseline.items.length]
        return { ...row, item: { ...row.item, id: 2500 + i, issue_number: 500 + i, issue_title: 'Work sample ' + i } }
      }),
    } })
  })

  await page.addInitScript(() => {
    const theme = new URLSearchParams(location.search).get('work_test_theme')
    if (theme) localStorage.setItem('theme', theme)
  })
  for (const width of [1440, 390]) {
    for (const theme of ['light', 'dark'] as Theme[]) {
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/work?team_id=' + team.id + '&work_test_theme=' + theme)
      await expect(page.locator('html')).toHaveClass(new RegExp('(^|\\s)' + theme + '(\\s|$)'))
      const scope = page.getByRole('combobox', { name: 'Work scope' })
      await expect(scope).toHaveValue(String(campaign.id))
      await expect(page.getByText('3 items in milestone:release-demo')).toBeVisible()
      await expect(page.locator(ROW)).toHaveCount(3)
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
      expect(await contrastFailures(page.locator('main'))).toEqual([])

      await scope.selectOption('all')
      await expect(page.getByText('13 items, all time')).toBeVisible()
      await expect(page.locator(ROW)).toHaveCount(13)
      await page.goto('/work')
      await expect(scope).toHaveValue('all')
      await expect(page.getByText('13 items, all time')).toBeVisible()
    }
  }
})

test('@active no finished row shows a waiting message', async ({ page }) => {
  await page.goto('/work?category=finished')
  const finished = page.locator(ROW).filter({ hasText: 'Rename the sync command' })
  await expect(finished).toHaveCount(1)
  await expect(finished).not.toContainText(/waiting/i)
})

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the Work list meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await page.goto('/work')
    await expect(page.locator(ROW).first()).toBeVisible()
    const failures = await contrastFailures(page.locator('main'))
    expect(failures, JSON.stringify(failures)).toEqual([])
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}


for (const width of [1280, 390]) {
  for (const theme of ['light', 'dark'] as Theme[]) {
    test('@active the owner queue persists and fits at ' + width + ' px in ' + theme, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await useTheme(page, theme)
      const response = await page.request.get('/api/v1/factory/work-items?category=open')
      expect(response.ok()).toBe(true)
      const current: WorkListResponse = await response.json()
      const sample = current.items.find(item => item.owner)
      expect(sample?.owner).toBeTruthy()
      const owner = String(sample!.owner!.slot_id)
      await page.route(url => url.pathname.endsWith('/factory/work-items') &&
        url.searchParams.get('category') === 'queued' && url.searchParams.get('owner_slot_id') === owner,
      route => route.fulfill({ json: {
        ...current, total: 2, next_cursor: null, has_more: false,
        items: [1, 2].map(position => ({
          ...sample!, owner_queue_position: position, category: 'queued',
          item: { ...sample!.item, id: 900 + position, dispatch_status: 'pending' },
        })),
      } }))
      await page.goto('/work')
      await page.getByRole('button', { name: 'Filter', exact: true }).click()
      const select = page.getByRole('combobox', { name: 'Owner', exact: true })
      await select.selectOption(owner)
      await page.getByRole('button', { name: 'Queued', exact: true }).click()
      await expect(page).toHaveURL(/owner_slot_id=\d+/)
      await page.reload()
      await page.getByRole('button', { name: 'Filter', exact: true }).click()
      await expect(select).toHaveValue(owner)
      const rows = page.locator(ROW)
      await expect(rows).toHaveCount(2)
      for (const [index, label] of ['next', '2nd'].entries()) {
        const ordinal = rows.nth(index).getByText(new RegExp('^' + label + '\\b'))
        const { clientWidth, scrollWidth } = await ordinal.evaluate(element => ({
          clientWidth: element.clientWidth,
          scrollWidth: element.scrollWidth,
        }))
        expect(clientWidth, `${label} has room in its row`).toBeGreaterThan(0)
        expect(scrollWidth, `${label} fits without clipping`).toBeLessThanOrEqual(clientWidth)
        await expect(ordinal).toHaveText(label)
      }
      await expect(page.getByText(/^Expected order, recomputed on each poll/)).toBeVisible()
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
      expect(await contrastFailures(page.locator('main'))).toEqual([])
    })
  }
}
