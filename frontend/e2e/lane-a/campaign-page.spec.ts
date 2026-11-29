import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'

// #1493 (#1253 piece 4): one short spec for the whole live campaign page: the header, the five headline tiles and the
// top bottlenecks with their evidence. The snapshot route is mocked. The page reads recorded data only and applies nothing.
const metric = (name: string, value: number, over = {}) => ({ name, counting_unit: 'issue', value, sample_count: 63, unknown_count: 0,
  unknown_reasons: [], source: 'x', coverage: 'full', ...over })
const stage = (over = {}) => ({ key: 'waiting:decision:the Leader', group: 'waiting', stage: 'decision', actor: 'the Leader', credited_seconds: 15120,
  share: 0.27, items: 14, median_seconds: 540, small_sample: false, coverage: 'full', ...over })
const stages = [
  stage(),
  stage({ key: 'process:required_check:e2e', group: 'process', stage: 'required_check', actor: 'e2e', credited_seconds: 11160, share: 0.2, items: 41, median_seconds: 300 }),
  stage({ key: 'waiting:decision:the-release-candidate-integration-reviewer-long-name', actor: 'the-release-candidate-integration-reviewer-long-name',
    credited_seconds: 8280, share: 0.15, items: 8, small_sample: true }),
  stage({ key: 'process:review:V1', group: 'process', stage: 'review', actor: 'V1', credited_seconds: 6840, share: 0.12, items: 41 }),
]
const window = (over = {}) => ({ window: 'whole_campaign', label: 'Whole campaign', started_at: '2026-11-26T08:00:00', as_of: new Date().toISOString(),
  coverage: 'full', unknown_reasons: [], items: 41, credited_seconds: 55800, state: 'ranked', stages, largest_observed: null, ...over })
const SNAPSHOT = {
  schema_version: 1, source: 'live', frozen_at: null, reason: null,
  campaign: { id: 41, selector: 'label:release-candidate-release-candidate-ab', status: 'active', started_at: '2026-11-26T08:00:00', finished_at: null,
    team: { id: 9, name: 'synth-city-v4.4' } },
  snapshot: { campaign_id: 41, started_at: '2026-11-26T08:00:00', as_of: new Date().toISOString(),
    metrics: [metric('issues_in_scope', 63), metric('merged', 41), metric('deferred', 3), metric('closed_without_delivery', 1)],
    recorded_coverage: [], item_time: { items: 41, timed: 41, coverage: 'full', unknown_reasons: [], bands: [
      { band: '0-100', items: 41, timed: 41, median_seconds: 2280, p85_seconds: 4260, small_sample: false, coverage: 'full', unknown_reasons: [] }] },
    friction: { hand_merges: metric('hand_merges', 2, { counting_unit: 'pull_request', sample_count: 39 }),
      decision_waits: metric('decision_waits', 23), decision_wait_seconds: metric('decision_wait_seconds', 24480) },
    bottlenecks: { whole_campaign: window(), last_four_hours: window({ window: 'last_four_hours', label: 'Last 4 hours' }),
      minimum_share: 0.1, minimum_items: 5, new_since_last_visit: null } },
}
const open = async (page: import('@playwright/test').Page, width: number, theme: Theme) => {
  await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
  await useTheme(page, theme)
  await page.addInitScript(() => {
    const copied: string[] = []
    Object.defineProperty(window, '__copied', { value: copied })
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (text: string) => { copied.push(text) } }, configurable: true })
  })
  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: SNAPSHOT }))
  await page.route('**/api/v1/factory/campaigns/41/asks', route => route.fulfill({ json: [] }))
  await page.goto('/insights/retrospectives/41')
  await expect(page.getByRole('group', { name: 'Headline' })).toBeVisible()
}

test('@active the page shows the header, the five tiles and the top three bottlenecks, and no Ask or Finish control', async ({ page }) => {
  await open(page, 1440, 'light')
  await expect(page.getByRole('heading', { name: /label:release-candidate/ })).toBeVisible()
  const tiles = page.getByRole('group', { name: 'Headline' })
  for (const name of ['Merged against scope', 'Item time, dispatch to merge', 'Cost so far (API-equivalent)', 'Hand merges', 'Waits on a decision']) {
    await expect(tiles.getByText(name)).toBeVisible()
  }
  const top = page.getByRole('region', { name: 'Top bottlenecks' })
  await expect(top.getByRole('article')).toHaveCount(3)
  await expect(top.getByRole('article').first()).toContainText('Waiting for the Leader')
  await expect(top).toContainText('Also above the thresholds: Review: V1')
  await expect(page.getByRole('button', { name: /ask|finish/i })).toHaveCount(0)
  await expect(page.getByRole('region', { name: "Agents' views" })).toContainText('No agent has been asked')
})

test('@active Copy evidence copies the text that the card shows, and the settings link has no value', async ({ page }) => {
  await open(page, 1440, 'dark')
  const card = page.getByRole('region', { name: 'Top bottlenecks' }).getByRole('article').first()
  await card.getByRole('button', { name: 'Copy evidence' }).click()
  await expect(card.getByText('Copied')).toBeVisible()
  const copied = await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)
  expect(copied).toHaveLength(1)
  expect(copied[0]).toContain('Stage: decision (waiting on someone)')
  expect(copied[0]).toContain('Actor: the Leader')
  expect(copied[0]).toContain('Time: 4 h 12 min · 27% of waiting and process time (15 h 30 min across 41 items)')
  await expect(card).toContainText('4 h 12 min · 27% of waiting and process time · 14 items')
  await expect(card.getByRole('link', { name: /settings/i })).toHaveAttribute('href', '/teams/9')
})

for (const [width, theme] of [[1440, 'light'], [1440, 'dark'], [390, 'light'], [390, 'dark']] as [number, Theme][]) {
  test(`@active the page fits ${width} px in the ${theme} theme, with a long selector and a long actor name`, async ({ page }) => {
    await open(page, width, theme)
    await expect(page.getByRole('region', { name: 'Top bottlenecks' })).toBeVisible()
    const document_ = await page.evaluate(() => ({ s: document.documentElement.scrollWidth, c: document.documentElement.clientWidth }))
    expect(document_.s, 'the document does not scroll sideways').toBeLessThanOrEqual(document_.c)
    const panel = await page.locator('main').evaluate(element => ({ s: element.scrollWidth, c: element.clientWidth }))
    expect(panel.s, 'the main panel does not scroll sideways').toBeLessThanOrEqual(panel.c)
    const clipped = await page.locator('main').evaluate(root => [...root.querySelectorAll('*')]
      // Text for screen readers is clipped on purpose (sr-only), and a table scroll region scrolls on purpose.
      .filter(element => !element.classList.contains('sr-only') && element.scrollWidth > element.clientWidth + 1
        && getComputedStyle(element).display !== 'inline' && getComputedStyle(element).overflowX !== 'auto')
      .map(element => `${element.tagName}:${(element.textContent ?? '').slice(0, 40)}`))
    expect(clipped, 'no clipped text').toEqual([])
    expect(await contrastFailures(page.locator('main'))).toEqual([])
  })
}
