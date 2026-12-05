import { expect, test } from '../support/guard'

// #538: a page for an ID that does not exist stops polling after its 404 or
// 422. The guard fails the journey on any repeated request after a 4xx.
// @active since #538 merged into release/v3.1 (PR #568).
// #1648: the shared reads poll every 15, 30 or 60 seconds. A page clock runs two complete 30-second intervals, the
// longest interval that a detail page could poll at, after the invalid answer. The page's own timers fire during
// that time, so a page that keeps polling repeats its request. The control journey proves that the same clock makes
// a healthy page poll twice, so the window cannot be too short to see a repeat.

const POLL_INTERVAL_MS = 30_000
const INTERVALS = 2
const STEP_MS = 5_000
const STEP_PAUSE_MS = 200

const cases = [
  { route: '/work/999999', api: /\/api\/v1\/factory\/work-items\/999999$/, status: 404 },
  { route: '/repositories/999999', api: /\/api\/v1\/factory\/repositories\/999999$/, status: 404 },
  { route: '/work/not-a-number', api: /\/api\/v1\/factory\/work-items\/not-a-number$/, status: 422 },
]

/**
 * Run the page's timers through complete polling intervals, a margin each. The clock moves in small steps, with a
 * real pause after each: a poll sets its next timer only when its answer arrives, so one long jump would fire
 * a single poll.
 */
async function runIntervals(page: import('@playwright/test').Page, count: number) {
  for (let elapsed = 0; elapsed < count * (POLL_INTERVAL_MS + 1_000); elapsed += STEP_MS) {
    await page.clock.runFor(STEP_MS)
    await page.waitForTimeout(STEP_PAUSE_MS)
  }
  await page.waitForLoadState('networkidle')
}

for (const { route, api, status } of cases) {
  test(`@active ${route} sends no request again after its ${status}`, async ({ page, guard }) => {
    guard.expectStatus('GET', api, status)
    const reads: string[] = []
    page.on('request', request => { if (request.method() === 'GET' && api.test(request.url())) reads.push(request.url()) })
    await page.clock.install()
    const answered = page.waitForResponse(r => api.test(r.url()) && r.status() === status)
    await page.goto(route)
    await answered
    const before = await page.evaluate(() => Date.now())
    await runIntervals(page, INTERVALS)
    expect(await page.evaluate(() => Date.now()) - before, 'the page clock ran two complete intervals').toBeGreaterThanOrEqual(INTERVALS * POLL_INTERVAL_MS)
    expect(reads, 'the invalid endpoint was read exactly once').toHaveLength(1)
    expect(guard.clientErrorKeys().length).toBeGreaterThan(0)
  })
}

test('@active the same clock makes a healthy list page poll twice, so the window can see a repeat', async ({ page }) => {
  const reads: string[] = []
  const api = /\/api\/v1\/factory\/work-items(\?|$)/
  page.on('request', request => { if (request.method() === 'GET' && api.test(request.url())) reads.push(request.url()) })
  await page.clock.install()
  await page.goto('/work')
  await expect(page.getByRole('heading', { name: 'Work', exact: true })).toBeVisible()
  await page.waitForLoadState('networkidle')
  const first = reads.length
  expect(first).toBeGreaterThanOrEqual(1)
  await runIntervals(page, INTERVALS)
  expect(reads.length - first, `two background polls of the Work list`).toBeGreaterThanOrEqual(2)
})
