import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { enterDirectorKey } from '../support/director-key'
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
const open = async (page: import('@playwright/test').Page, width: number, theme: Theme, body: object = SNAPSHOT) => {
  await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
  await useTheme(page, theme)
  await page.addInitScript(() => {
    const copied: string[] = []
    Object.defineProperty(window, '__copied', { value: copied })
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (text: string) => { copied.push(text) } }, configurable: true })
  })
  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: body }))
  await page.route('**/api/v1/factory/campaigns/41/asks', route => route.fulfill({ json: [] }))
  await page.goto('/insights/retrospectives/41')
  await expect(page.getByRole('group', { name: 'Headline' })).toBeVisible()
}

test('@active the page shows the header, the five tiles and the top three bottlenecks, and without the Director key no Ask or Finish control', async ({ page }) => {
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
  await expect(page.getByRole('region', { name: "Agents' views" })).toContainText('No asks are available to display.')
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

// #1502: the Director finishes, early or not; the confirmation lists the open issues, frozen as open.
const READY = { ...SNAPSHOT, ready_to_finish: true }
const OPEN_ISSUES = [{ repo: 'o/a1', issue_number: 7, title: 'An open issue with a long title that has to wrap on a narrow screen', state: 'open' },
  { repo: 'o/b2', issue_number: 3, title: 'Another open issue', state: 'open' }]
const FINISH = /\/api\/v1\/agent-teams\/campaigns\/41\/finish$/
const routeFinish = async (page: import('@playwright/test').Page, post: (route: import('@playwright/test').Route) => Promise<void>) => {
  await page.route(FINISH, route => route.request().method() === 'GET'
    ? route.fulfill({ json: { campaign_id: 41, status: 'active', open_issues: OPEN_ISSUES, staged_snapshot_id: null } })
    : post(route))
}

test('@active the Director finishes early: the confirmation lists the open issues, frozen as open', async ({ page }) => {
  await open(page, 1440, 'light', READY)
  await expect(page.getByRole('status', { name: 'Ready to finish' })).toContainText('Every member issue is merged, closed, deferred or superseded.')
  await expect(page.getByRole('button', { name: /^Finish campaign/ })).toHaveCount(0)
  let posted: unknown = null
  await routeFinish(page, async (route) => {
    posted = route.request().postDataJSON()
    await route.fulfill({ json: { campaign_id: 41, status: 'finishing', open_issues: OPEN_ISSUES, staged_snapshot_id: 5 } })
  })
  await enterDirectorKey(page)
  await page.getByRole('button', { name: 'Finish campaign…' }).click()
  const dialog = page.getByRole('alertdialog', { name: 'Finish the campaign?' })
  await expect(dialog).toContainText('2 issues are still open. They are frozen as open, not as deferred.')
  await expect(dialog.getByRole('list', { name: 'Open issues' }).getByRole('listitem')).toHaveText([
    'o/a1#7 An open issue with a long title that has to wrap on a narrow screen', 'o/b2#3 Another open issue'])
  await dialog.getByRole('button', { name: 'Finish campaign' }).click()
  await expect(page.getByRole('status', { name: 'Finish', exact: true })).toContainText('Finishing')
  expect(posted).toEqual({ confirm: 'FINISH', expected_open_issues: [['o/a1', 7], ['o/b2', 3]] })
})

test('@active a refused Finish shows the server\'s reason', async ({ page, guard }) => {
  await open(page, 1440, 'dark', READY)
  guard.expectStatus('POST', FINISH, 403)
  await routeFinish(page, route => route.fulfill({ status: 403,
    json: { detail: { code: 'director_action_not_via_mail', message: 'Director actions are not available through Mail.' } } }))
  await enterDirectorKey(page)
  await page.getByRole('button', { name: 'Finish campaign…' }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Finish campaign' }).click()
  await expect(page.getByRole('alert').filter({ hasText: 'Finish was refused' }))
    .toContainText('Finish was refused: Director actions are not available through Mail.')
})

// V1 review 550: Finish addresses the whole campaign, so a failed repository view does not offer it.
test('@active with a repository chosen whose snapshot fails, no whole-campaign Finish is offered at 390 px', async ({ page, guard }) => {
  const REPOSITORY = /\/api\/v1\/factory\/campaigns\/41\/snapshot\?.*repository=/
  guard.expectStatus('GET', REPOSITORY, 503)
  await page.setViewportSize({ width: 390, height: 844 })
  await useTheme(page, 'light')
  const repositories = ['o/app', 'o/docs'].map(repo => ({ repo, issues: 1, complete: true, reason: null }))
  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: { ...READY, snapshot: { ...READY.snapshot, repositories } } }))
  await page.route(REPOSITORY, route => route.fulfill({ status: 503, json: { detail: 'unavailable' } }))
  await page.route('**/api/v1/factory/campaigns/41/asks', route => route.fulfill({ json: [] }))
  await page.goto('/insights/retrospectives/41')
  await enterDirectorKey(page)
  await expect(page.getByRole('button', { name: 'Finish campaign…' })).toBeVisible()
  // The key stays stored in this tab; the repository view still offers no Finish.
  await page.goto('/insights/retrospectives/41?repository=o/app')
  await expect(page.getByRole('alert').filter({ hasText: 'The snapshot of o/app could not be read' })).toBeVisible()
  await expect(page.getByRole('button', { name: /^Finish campaign/ })).toHaveCount(0)
  await expect(page.getByRole('status', { name: 'Ready to finish' })).toHaveCount(0)
})

const fits = async (page: import('@playwright/test').Page, root: import('@playwright/test').Locator) => {
  const document_ = await page.evaluate(() => ({ s: document.documentElement.scrollWidth, c: document.documentElement.clientWidth }))
  expect(document_.s, 'the document does not scroll sideways').toBeLessThanOrEqual(document_.c)
  const clipped = await root.evaluate(element => [element, ...element.querySelectorAll('*')]
    .filter(node => !node.classList.contains('sr-only') && node.scrollWidth > node.clientWidth + 1
      && getComputedStyle(node).display !== 'inline' && getComputedStyle(node).overflowX !== 'auto')
    .map(node => `${node.tagName}:${(node.textContent ?? '').slice(0, 40)}`))
  expect(clipped, 'no clipped text').toEqual([])
  expect(await contrastFailures(root)).toEqual([])
}

for (const [width, theme] of [[1440, 'light'], [1440, 'dark'], [390, 'light'], [390, 'dark']] as [number, Theme][]) {
  test(`@active the finish prompt and its confirmation fit ${width} px in the ${theme} theme`, async ({ page }) => {
    await open(page, width, theme, READY)
    await routeFinish(page, route => route.abort())
    await enterDirectorKey(page)
    await expect(page.getByRole('status', { name: 'Ready to finish' })).toBeVisible()
    await fits(page, page.locator('main'))
    await page.getByRole('button', { name: 'Finish campaign…' }).click()
    const dialog = page.getByRole('alertdialog', { name: 'Finish the campaign?' })
    await expect(dialog.getByRole('list', { name: 'Open issues' })).toBeVisible()
    await fits(page, dialog)
  })
}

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
