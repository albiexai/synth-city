import askListRoute from '../../tests/fixtures/factory/campaign-asks-route.json' with { type: 'json' }
import askCreateRoute from '../../tests/fixtures/factory/campaign-ask-create-route.json' with { type: 'json' }
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { DIRECTOR_KEY, enterDirectorKey } from '../support/director-key'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'
import v44 from '../../tests/fixtures/campaign/v44-campaign-page.json' with { type: 'json' }
import growth from '../../tests/fixtures/campaign/suite-growth.json' with { type: 'json' }
import type { SnapshotReviews, SnapshotReviewStats } from '../../src/types/factory'

// #1493 (#1253 piece 4): one short spec for the whole live campaign page: the header, the five headline tiles and the
// top bottlenecks with their evidence. The snapshot route is mocked. The page reads recorded data only and applies nothing.
const ASK_LIST = `**${askListRoute.path.replace('{campaign_id}', '41')}`

test.beforeEach(async ({ page }) => {
  await page.route(url => url.pathname === '/api/v1/agent-teams/campaigns/41/pace-summary', route => {
    if (route.request().method() !== 'GET') return route.fallback()
    return route.fulfill({ json: { status: 'not_requested', author_role: null, pace_summary: null } })
  })
})

const metric = (name: string, value: number | null, over = {}) => ({ name, counting_unit: 'issue', value, sample_count: 63, unknown_count: 0,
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
// ``tab`` is the campaign page tab to open: '' is Overview, the default (#1571 part 5).
const open = async (page: import('@playwright/test').Page, width: number, theme: Theme, body: object = SNAPSHOT, tab = '') => {
  await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
  await useTheme(page, theme)
  await page.addInitScript(() => {
    const copied: string[] = []
    Object.defineProperty(window, '__copied', { value: copied })
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (text: string) => { copied.push(text) } }, configurable: true })
  })
  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: body }))
  await page.route(ASK_LIST, route => route.fulfill({ json: [] }))
  // #1535: with a Director key the page reads the team summary for the Supervisor binding. Unknown here: no Supervisor Ask.
  await page.route('**/api/v1/agent-teams/presets/*/summary', route => route.fulfill({ json: { preset_id: 9, supervisor_observation: null } }))
  // #1536: with a Director key the page reads the Mail roster, the scopes and the slots for the verifiers. None here: no verifier Ask.
  await page.route('**/api/v1/agent-mail/team*', route => route.fulfill({ json: { members: [] } }))
  await page.route('**/api/v1/agent-teams/presets/*/github-scopes*', route => route.fulfill({ json: { scopes: [] } }))
  await page.route('**/api/v1/agent-teams/presets/*', route => route.fulfill({ json: { id: 9, slots: [] } }))
  await page.goto(`/insights/retrospectives/41${tab ? `?tab=${tab}` : ''}`)
  await expect(page.getByRole('navigation', { name: 'Campaign sections' })).toBeVisible()
  if (!tab) await expect(page.getByRole('group', { name: 'Headline' })).toBeVisible()
}
const tabLink = (page: import('@playwright/test').Page, name: string) =>
  page.getByRole('navigation', { name: 'Campaign sections' }).getByRole('link', { name })
const TAB_HEADING = { Overview: 'Size', Analysis: 'Where the time went', Quality: 'Friction', Lessons: "Agents' views" } as const
type CampaignTabName = keyof typeof TAB_HEADING
const openTab = async (page: import('@playwright/test').Page, name: CampaignTabName) => {
  const link = tabLink(page, name)
  await link.click()
  await expect(link).toHaveAttribute('aria-current', 'page')
  await expect(page.getByRole('heading', { name: TAB_HEADING[name], exact: true })).toBeVisible()
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))))
}

const EMPTY_REVIEW_STATS: SnapshotReviewStats = {
  items: 0, rounds: { '0': 0, '1': 0, '2': 0, '3+': 0 }, median_rounds: null,
  first_pass_accepted: 0, first_pass_rate: null, causes: [],
}
const REVIEWS: SnapshotReviews = {
  overall: {
    items: 3, unknown_items: 1, rounds: { '0': 1, '1': 1, '2': 0, '3+': 1 }, median_rounds: 1,
    first_pass_accepted: 1, first_pass_rate: 1 / 3, causes: [{ cause: null, count: 2 }],
  },
  by_size: [
    { ...EMPTY_REVIEW_STATS, band: '0-100', items: 1, rounds: { ...EMPTY_REVIEW_STATS.rounds, '1': 1 },
      median_rounds: 1, first_pass_accepted: 1, first_pass_rate: 1 },
    { ...EMPTY_REVIEW_STATS, band: '101-400' },
    { ...EMPTY_REVIEW_STATS, band: 'over-400', items: 1, rounds: { ...EMPTY_REVIEW_STATS.rounds, '3+': 1 },
      median_rounds: 3, first_pass_rate: 0, causes: [{ cause: null, count: 2 }] },
    { ...EMPTY_REVIEW_STATS, band: 'unknown', items: 1, unknown_items: 1, rounds: { ...EMPTY_REVIEW_STATS.rounds, '0': 1 },
      median_rounds: 0, first_pass_rate: 0 },
  ],
  coverage: 'partial', unknown_reasons: ['attempt_unproven'],
}

// #1571 part 4: the per-check CI detail has its own page. This snapshot has one required check, named like a bottleneck stage.
const ciMetric = (name: string, value: number, over = {}) => metric(name, value, { counting_unit: 'second', sample_count: 12, ...over })
const ciCheck = (name: string) => ({ repository: 'o/app', app_id: 15368, app_slug: 'github-actions', check_name: name,
  median_seconds: ciMetric('median', 3420), p85_seconds: ciMetric('p85', 3900), queue_seconds: ciMetric('queue', 30), runner_seconds: ciMetric('runner', 9000) })
const WITH_CI = { ...SNAPSHOT, snapshot: { ...SNAPSHOT.snapshot, ci: {
  observed_checks: metric('observed_checks', 640, { counting_unit: 'check_run' }),
  item_time_share: metric('ci_item_time_share', 0.19, { counting_unit: 'fraction' }),
  slowest_required_check: ciCheck('e2e'), required_checks: [ciCheck('e2e')], non_required_checks: [],
  check_outcomes: [{ ...ciCheck('e2e'), reruns: metric('reruns', 4), flaky_heads: metric('flaky_heads', 3) }],
  queue_under_load: { quiet_queue_seconds: ciMetric('quiet', 20), loaded_queue_seconds: ciMetric('loaded', 140) },
} } }

test('@active the page shows the header, the five tiles and the top three bottlenecks, and without the Director key no Ask or Finish control', async ({ page }) => {
  await open(page, 1440, 'light', WITH_CI)
  await expect(page.getByRole('heading', { name: /label:release-candidate/ })).toBeVisible()
  // #1637 part A: an active campaign of a team has one Adjust start action in the header.
  await expect(page.getByRole('button', { name: 'Adjust start' })).toHaveCount(1)
  const tiles = page.getByRole('group', { name: 'Headline' })
  for (const name of ['Merged against scope', 'Item time, dispatch to merge', 'Cost so far (API-equivalent)', 'Hand merges', 'Waits on a decision']) {
    await expect(tiles.getByText(name)).toBeVisible()
  }
  // #1571 part 5: each tab is a navigation. The bottlenecks are on Analysis, the agents' views on Lessons and CI on Quality (#1992).
  await tabLink(page, 'Analysis').click()
  await expect(page).toHaveURL(/\?tab=analysis$/)
  const top = page.getByRole('region', { name: 'Top bottlenecks' })
  await expect(top.getByRole('article')).toHaveCount(3)
  await expect(top.getByRole('article').first()).toContainText('Waiting for the Leader')
  await expect(top).toContainText('Also above the thresholds: Review: V1')
  await expect(page.getByRole('button', { name: /ask|finish/i })).toHaveCount(0)
  await tabLink(page, 'Lessons').click()
  await expect(page).toHaveURL(/\?tab=lessons$/)
  await expect(page.getByRole('region', { name: "Agents' views" })).toContainText('No asks are available to display.')
  await page.goBack()
  await expect(tabLink(page, 'Analysis')).toHaveAttribute('aria-current', 'page')
  await tabLink(page, 'Quality').click()
  // #1571 part 4: the summary shows the flakiest check and links to the CI page; a required-check card links to its check there.
  await expect(page.getByRole('region', { name: 'CI' })).toContainText('Flakiest check')
  await page.getByRole('region', { name: 'CI' }).getByRole('link', { name: 'All CI checks ›' }).click()
  await expect(page).toHaveURL(/\/insights\/retrospectives\/41\/ci$/)
  await expect(page.getByRole('heading', { name: /^CI checks/ })).toBeVisible()
  await expect(page.getByRole('list', { name: 'Required checks' })).toBeVisible()
  await expect(page.getByRole('list', { name: 'Check outcomes' })).toBeVisible()
  await page.goBack()
  await tabLink(page, 'Analysis').click()
  await page.getByRole('region', { name: 'Top bottlenecks' }).getByRole('link', { name: 'Open this check in CI' }).first().click()
  await expect(page).toHaveURL(/\/insights\/retrospectives\/41\/ci\?check=/)
  const required = page.getByRole('list', { name: 'Required checks' })
  await expect(required).toBeVisible()
  await expect(required.locator('[aria-current="true"]')).toHaveCount(1)
})

test('@active Copy evidence copies the text that the card shows, and the settings link has no value', async ({ page }) => {
  await open(page, 1440, 'dark', { ...SNAPSHOT, snapshot: { ...SNAPSHOT.snapshot, reviews: REVIEWS } }, 'analysis')
  const card = page.getByRole('region', { name: 'Top bottlenecks' }).getByRole('article').first()
  await card.getByRole('button', { name: 'Copy evidence' }).click()
  await expect(card.getByText('Copied')).toBeVisible()
  const copied = await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)
  expect(copied).toHaveLength(1)
  expect(copied[0]).toContain('Stage: decision (waiting on someone)')
  expect(copied[0]).toContain('Actor: the Leader')
  expect(copied[0]).toContain('Time: 4 h 12 min · 27% of waiting and process time (15 h 30 min across 41 items)')
  expect(copied[0]).toContain('Review rounds and first-pass acceptance')
  expect(copied[0]).toContain('Overall · n = 3 · 0 rounds = 1, 1 rounds = 1, 2 rounds = 0, 3+ rounds = 1')
  expect(copied[0]).toContain('First pass 1 of 3 (33.3%) · Blocking causes Cause not recorded (2)')
  expect(copied[0]).toMatch(/Unknown · n = 1[^\n]*Unknown review evidence 1/)
  await expect(card).toContainText('4 h 12 min · 27% of waiting and process time · 14 items')
  await expect(card.getByRole('link', { name: /settings/i })).toHaveAttribute('href', '/teams/9')
})

const PIN_URL = '/insights/retrospectives/41?version=7'
const PIN_READ = /\/api\/v1\/factory\/campaigns\/41\/snapshot\/versions\/7$/
const PIN_CUTOFF = '2026-11-29T03:20:00Z'
const PIN = {
  snapshot_version_id: 7, snapshot_version: 3, calculation_version: 'v12', cutoff: PIN_CUTOFF,
  snapshot: { ...SNAPSHOT.snapshot, as_of: PIN_CUTOFF,
    bottlenecks: { ...SNAPSHOT.snapshot.bottlenecks, whole_campaign: window({ stages: [stages[1]] }) },
    metrics: [metric('issues_in_scope', 63), metric('merged', 17)] },
}
const PINNED_ASK = {
  id: 10, campaign_id: 41, role: 'leader', agent_key: 'member:1', agent_label: 'Leader', status: 'open',
  created_at: PIN_CUTOFF, referenced_version_id: 7, referenced_version: 3, page_link: PIN_URL,
  state: 'known', stale: true, metrics_unchanged: false, reply: null, lesson: null,
}

const BOTTLENECK_VERIFIER = 'V2 Release Candidate Integration and Deployment Verification Reviewer'
const BOTTLENECK_ROLES = {
  leader: { label: 'Leader', recipient: 'the Leader', agentKey: 'member:1' },
  supervisor: { label: 'Supervisor', recipient: 'the Supervisor', agentKey: 'supervisor:6' },
  verifier: { label: BOTTLENECK_VERIFIER, recipient: BOTTLENECK_VERIFIER, agentKey: 'member:4' },
}

for (const [width, theme, role] of [[1280, 'light', 'leader'], [1280, 'dark', 'supervisor'], [390, 'light', 'verifier'], [390, 'dark', 'verifier']] as const) {
  test(`@active a bottleneck Ask carries its evidence to the ${role} at ${width} px in ${theme}`, async ({ page }) => {
    await open(page, width, theme, SNAPSHOT, 'analysis')
    const to = BOTTLENECK_ROLES[role]
    let posted: unknown
    let list: object[] = []
    await page.route('**/api/v1/agent-teams/presets/*/summary', route => route.fulfill({
      json: { preset_id: 9, supervisor_observation: { status: 'healthy', actor_id: 6 } },
    }))
    await page.route('**/api/v1/agent-mail/team*', route => route.fulfill({
      json: { members: [{ id: 4, team_preset_id: 9, team_slot_id: 4, role: 'verifier', display_name: BOTTLENECK_VERIFIER }] },
    }))
    await page.route('**/api/v1/agent-teams/presets/*', route => route.fulfill({
      json: { id: 9, slots: [{ id: 4, role: 'verifier', enabled: true }] },
    }))
    await page.route(PIN_READ, route => route.fulfill({ json: { ...PIN, snapshot: { ...PIN.snapshot, bottlenecks: SNAPSHOT.snapshot.bottlenecks } } }))
    await page.route(ASK_LIST, route => {
      if (route.request().method() !== 'POST') return route.fulfill({ json: list })
      const question = route.request().postDataJSON()
      posted = question
      const ask = { ...PINNED_ASK, role, agent_key: to.agentKey, agent_label: to.label, director_question: question.director_question }
      list = [{ ...ask, status: 'answered', reply: { id: 19, body: 'Batch the decision waits.', created_at: PIN_CUTOFF, snapshot_version_id: 7 } }]
      return route.fulfill({ status: 201, json: ask })
    })
    await enterDirectorKey(page)
    const card = page.getByRole('region', { name: 'Top bottlenecks' }).getByRole('article').first()
    await expect(card.getByRole('button', { name: /about this$/ })).toHaveCount(3)
    await fits(page, card)
    await card.getByRole('button', { name: 'Copy evidence' }).click()
    const [evidence] = await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)
    await card.getByRole('button', { name: `Ask ${to.recipient} about this` }).click()
    const dialog = page.getByRole('dialog')
    const selected = dialog.getByRole('region', { name: 'Bottleneck evidence as selected' })
    expect(await selected.locator('p').last().textContent()).toBe(evidence)
    await dialog.getByLabel('Your question (optional)').fill('Keep the original evidence.')
    await fits(page, dialog)
    await dialog.getByRole('button', { name: 'Send' }).click()
    await tabLink(page, 'Lessons').click() // the answered ask is a card of the agents' views
    const answered = page.getByRole('article', { name: `${to.label}'s view` })
    await expect(answered.getByText('Judgement')).toBeVisible()
    await expect(answered).toContainText('Batch the decision waits.')
    expect(await answered.getByRole('region', { name: 'Bottleneck evidence as selected' }).locator('p').last().textContent()).toBe(evidence)
    const stored = [askCreateRoute.bottleneck_marker, ...evidence.split('\n').map(line => `> ${line}`), '', 'Keep the original evidence.'].join('\n')
    expect(posted).toEqual({ role, director_question: stored, ...(role === 'verifier' ? { member_id: 4 } : {}) })
    await answered.getByRole('link', { name: 'snapshot version 3' }).click()
    await expect(page).toHaveURL(new RegExp(`${PIN_URL.replace('?', '\\?')}$`))
    await tabLink(page, 'Analysis').click() // #1992: the pinned snapshot has the campaign tabs
    await expect(page).toHaveURL(new RegExp(`${PIN_URL.replace('?', '\\?')}&tab=analysis$`))
    await expect(page.getByRole('region', { name: 'Top bottlenecks' })).toContainText('Waiting for the Leader')
  })
}

for (const width of [1280, 390]) {
  for (const theme of ['light', 'dark'] as const) {
    test(`@active an ask opens its recorded snapshot at ${width}px in ${theme} mode`, async ({ page }) => {
      await open(page, width, theme, { ...SNAPSHOT, snapshot: PIN.snapshot })
      await page.route(ASK_LIST, route => route.fulfill({ json: [PINNED_ASK] }))
      await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: SNAPSHOT }))
      await page.route(PIN_READ, route => route.fulfill({ json: PIN }))
      await enterDirectorKey(page)
      const headline = page.getByRole('group', { name: 'Headline' })
      await expect(headline.getByText('17', { exact: true })).toBeVisible()
      await page.getByRole('button', { name: 'Refresh' }).click()
      await expect(headline.getByText('41', { exact: true })).toBeVisible()
      await tabLink(page, 'Lessons').click()
      await page.getByRole('link', { name: 'snapshot version 3' }).click()
      await expect(page).toHaveURL(/\/retrospectives\/41\?version=7$/)
      const pinned = page.getByRole('region', { name: 'Pinned campaign snapshot' })
      await expect(pinned).toContainText('Snapshot version 3')
      await expect(pinned).toContainText('Calculation version v12')
      await expect(pinned.locator('time')).toHaveAttribute('datetime', PIN_CUTOFF)
      await expect(headline.getByText('17', { exact: true })).toBeVisible()
      await expect(headline.getByText('41', { exact: true })).toHaveCount(0)
      await expect(pinned.getByRole('button', { name: /^(Ask|Finish|Recompute)/ })).toHaveCount(0)
      await expect(pinned.getByRole('link', { name: /settings/i })).toHaveCount(0)
      // #1992: the pinned snapshot has the campaign tabs, and a tab link keeps the pin.
      await tabLink(page, 'Analysis').click()
      await expect(page).toHaveURL(/\/retrospectives\/41\?version=7&tab=analysis$/)
      await expect(pinned.getByRole('region', { name: 'Top bottlenecks' })).toContainText('e2e')
      await expect(pinned.getByText('New since your last visit')).toHaveCount(0)
      await fits(page, pinned)
      await pinned.getByRole('link', { name: 'Back to campaign' }).click()
      await expect(headline.getByText('41', { exact: true })).toBeVisible()
      await expect(page.getByText('New since your last visit')).toHaveCount(0)
    })
  }
}

for (const [status, code, message] of [
  [404, 'campaign_ask_pin_not_found', 'This snapshot pin is unknown.'],
  [409, 'campaign_ask_snapshot_unavailable', 'This pinned snapshot can no longer be reproduced.'],
] as const) {
  test(`@active a ${status} pin response shows its own notice without current figures`, async ({ page, guard }) => {
    guard.expectStatus('GET', PIN_READ, status)
    await page.route(PIN_READ, route => route.fulfill({ status, json: { detail: { code } } }))
    let liveReads = 0
    await page.route('**/api/v1/factory/campaigns/41/snapshot', route => {
      liveReads++
      return route.fulfill({ json: SNAPSHOT })
    })
    await page.goto(PIN_URL)
    await expect(page.getByRole('alert')).toHaveText(message)
    await expect(page.getByRole('group', { name: 'Headline' })).toHaveCount(0)
    expect(liveReads).toBe(0)
  })
}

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

test('@active a design finding blocks Finish until the Director accepts it with a reason', async ({ page }) => {
  await open(page, 390, 'light', READY)
  const reason = 'The current text fits the narrow layout.'
  const deliveryReason = 'The campaign closes while the next delivery stays open.'
  const delivery = { scope_id: 3, source_issue_number: 11, feature_digest: 'b'.repeat(64) }
  const legacyNote = { repo: 'o/a1', issue_number: 8, kind: 'closed_without_reference', acceptance_reason: null }
  const acceptedDelivery = { repo: 'o/b2', issue_number: 11, kind: 'delivery_accepted', acceptance_reason: deliveryReason }
  const finding = { id: 17, element: 'Empty state', detail: 'The current wording differs from the reference.',
    kind: 'differs', severity: 'minor', followup_issue_number: 14, accepted_at: null, acceptance_reason: null }
  let acceptance: unknown = null
  let deliveryAcceptance: unknown = null
  let confirmation: unknown = null
  await page.route('**/api/v1/agent-teams/campaign-design-findings/17/accept', async route => {
    acceptance = route.request().postDataJSON()
    await route.fulfill({ json: { ...finding, accepted_at: '2026-11-29T11:00:00Z', acceptance_reason: reason } })
  })
  await page.route('**/api/v1/agent-teams/campaigns/41/design-delivery/3/11/accept', async route => {
    deliveryAcceptance = route.request().postDataJSON()
    await route.fulfill({ json: acceptedDelivery })
  })
  await page.route(FINISH, async route => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ json: { campaign_id: 41, status: 'active', open_issues: OPEN_ISSUES, staged_snapshot_id: null,
        design_blockers: [
          ...(acceptance ? [] : [{ repo: 'o/a1', source_issue_number: 9, reason: 'design_followup_open', finding }]),
          ...(deliveryAcceptance ? [] : [{ repo: 'o/b2', source_issue_number: 11, reason: 'design_delivery_pending', finding: null, delivery }]),
        ],
        design_review_notes: deliveryAcceptance ? [legacyNote, acceptedDelivery] : [legacyNote] } })
      return
    }
    confirmation = route.request().postDataJSON()
    await route.fulfill({ json: { campaign_id: 41, status: 'finished', open_issues: OPEN_ISSUES, staged_snapshot_id: 5 } })
  })
  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: confirmation ? {
    ...SNAPSHOT, source: 'frozen', snapshot_version: 1, campaign: { ...SNAPSHOT.campaign, status: 'finished' },
    snapshot: { ...SNAPSHOT.snapshot, design_reviews: [{ id: 3, repo_owner: 'o', repo_name: 'a1', source_issue_number: 9,
      verdict: 'differs', reviewed_head_sha: 'a'.repeat(40),
      evidence: [{ kind: 'output', viewport: null, url: 'https://evidence.example/transcript' }],
      findings: [{ ...finding, accepted_at: '2026-11-29T11:00:00Z', acceptance_reason: reason }] }],
      design_review_notes: [legacyNote, acceptedDelivery] },
  } : READY }))

  await enterDirectorKey(page)
  await page.getByRole('button', { name: 'Finish campaign…' }).click()
  const dialog = page.getByRole('alertdialog', { name: 'Finish the campaign?' })
  const blocked = dialog.getByRole('region', { name: 'Design review blockers' })
  const finish = dialog.getByRole('button', { name: 'Finish campaign', exact: true })
  await expect(blocked.getByRole('link', { name: 'o/a1#9' })).toBeVisible()
  await expect(blocked.getByRole('link', { name: 'o/a1#14' })).toBeVisible()
  await expect(dialog.getByRole('list', { name: 'Design review notes' })).toContainText('o/a1#8 · Design review not applicable.')
  await expect(finish).toBeDisabled()
  await blocked.getByRole('button', { name: 'Review acceptance for Empty state' }).click()
  const accept = blocked.getByRole('button', { name: 'Accept finding' })
  await expect(accept).toBeDisabled()
  await blocked.getByLabel('Reason for acceptance').fill(reason)
  await accept.click()
  await expect(blocked.getByRole('link', { name: 'o/a1#14' })).toHaveCount(0)
  expect(acceptance).toEqual({ reason })
  await expect(finish).toBeDisabled()
  await blocked.getByRole('button', { name: 'Review delivery acceptance for o/b2#11' }).click()
  await blocked.getByLabel('Reason for acceptance').fill(deliveryReason)
  await blocked.getByRole('button', { name: 'Accept undelivered feature' }).click()
  await expect(finish).toBeEnabled()
  expect(deliveryAcceptance).toEqual({ feature_digest: delivery.feature_digest, reason: deliveryReason })
  await finish.click()
  await expect.poll(() => confirmation).toEqual({ confirm: 'FINISH', expected_open_issues: [['o/a1', 7], ['o/b2', 3]] })
  await page.getByRole('button', { name: 'Refresh' }).click()
  await tabLink(page, 'Quality').click()
  const evidence = page.getByRole('region', { name: 'Design reviews' })
  await expect(evidence).toContainText('o/a1#9 · Differs')
  await expect(evidence).toContainText(reason)
  await expect(evidence).toContainText(deliveryReason)
  await expect(evidence).toContainText('Design review not applicable.')
  await expect(evidence.getByRole('link', { name: 'Output evidence' })).toHaveAttribute('href', 'https://evidence.example/transcript')
})

test('@active the Director starts the next campaign from Retrospectives', async ({ page }) => {
  const team = { id: 901, name: 'Example team' }
  const recorded = { value: 1, coverage: 'full', reason: null }
  const previous = { id: 1, team, selector: 'milestone:Example 1.0', status: 'finished',
    started_at: '2026-11-01T08:00:00', finished_at: '2026-11-02T08:00:00', merged: recorded, in_scope: recorded,
    repositories: [], repositories_unknown_reason: 'no_repositories_watched', source: null }
  const backdated = '2026-11-03T09:30'
  const effectiveStart = await page.evaluate((value) => new Date(value).toISOString(), `${backdated}:27.303`)
  const live = { ...previous, id: 2, selector: 'milestone:Example 2.0', status: 'active',
    started_at: effectiveStart, finished_at: null }
  let posted: unknown = null
  let adjusted: unknown = null
  let offerFirstDispatch = false
  await page.route('**/api/v1/factory/repositories?*', (route) => route.fulfill({ json: { has_more: false,
    repositories: [{ scope_id: 1, github: { owner: 'example-org', name: 'example-app' }, team }] } }))
  await page.route('**/api/v1/factory/campaigns?*', (route) => {
    const status = new URL(route.request().url()).searchParams.get('status')
    const campaigns = [
      ...(posted && status !== 'finished' ? [live] : []),
      ...(status !== 'live' ? [previous] : []),
    ]
    return route.fulfill({ json: { campaigns, startable_teams: posted ? [] : [team], total: campaigns.length,
      counts: { live: posted ? 1 : 0, finished: 1 }, has_more: false } })
  })
  await page.route('**/api/v1/agent-teams/901/campaign/start', async (route) => {
    expect(route.request().headers()['x-synth-city-operator-token']).toBe(DIRECTOR_KEY)
    if (route.request().method() === 'PATCH') {
      adjusted = route.request().postDataJSON()
      await route.fulfill({ json: { campaign_id: live.id, status: 'active', started_at: (adjusted as { started_at: string }).started_at } })
      return
    }
    await route.fulfill({ json: { selectors: ['milestone:Example 2.0'],
      ...(offerFirstDispatch ? { first_dispatch: { started_at: effectiveStart, source: 'dispatch_audit' } } : {}),
    } })
  })
  await page.route('**/api/v1/agent-teams/901/campaign', async (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().headers()['x-synth-city-operator-token']).toBe(DIRECTOR_KEY)
    posted = route.request().postDataJSON()
    await route.fulfill({ status: 201, json: { campaign_id: live.id, status: 'active' } })
  })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/insights/retrospectives?status=finished')
  await expect(page.getByRole('row', { name: /Example 1\.0/ })).toContainText('Finished')
  await page.getByRole('button', { name: 'Start a campaign' }).click()
  await enterDirectorKey(page)
  const dialog = page.getByRole('dialog', { name: 'Start a campaign' })
  await expect(dialog.getByLabel('GitHub selector')).toHaveValue('milestone:Example 2.0')
  const startTime = dialog.getByLabel('Start time (local)')
  const firstDispatch = dialog.getByRole('button', { name: "Use the team's first dispatch" })
  await expect(startTime).not.toHaveValue('')
  await expect(firstDispatch).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Cancel' }).click()
  await expect(dialog).toBeHidden()

  offerFirstDispatch = true
  await page.getByRole('button', { name: 'Start a campaign' }).click()
  await expect(dialog.getByText('Set this to when the team started work; you can choose a time in the past.')).toBeVisible()
  await expect(startTime).not.toHaveValue(backdated)
  await dialog.getByLabel('GitHub selector').fill('label:another')
  await expect(firstDispatch).toHaveCount(0)
  await dialog.getByLabel('GitHub selector').fill('milestone:Example 2.0')
  await firstDispatch.click()
  await expect(startTime).toHaveValue(backdated)
  await expect(dialog.getByRole('button', { name: 'Start campaign' })).toBeDisabled()
  await dialog.getByLabel('Type START to confirm').fill('START')
  await dialog.getByRole('button', { name: 'Start campaign' }).click()
  await expect(page.getByRole('row', { name: /Example 2\.0/ })).toContainText('Live')
  await expect(page.getByRole('button', { name: 'Start a campaign' })).toHaveCount(0)
  expect(posted).toEqual({ selector: 'milestone:Example 2.0', started_at: effectiveStart, confirm: 'START' })
  // #1637 part A: the Director moves the start of the new campaign from its row. The request names the start that the row showed.
  const earlier = '2026-11-02T10:55'
  await page.getByRole('row', { name: /Example 2\.0/ }).getByRole('button', { name: 'Adjust start' }).click()
  const adjust = page.getByRole('dialog', { name: 'Adjust the start of this campaign' })
  await adjust.getByLabel('New start (local)').fill(earlier)
  await adjust.getByRole('button', { name: 'Move the start' }).click()
  await expect(adjust).toBeHidden()
  expect(adjusted).toEqual({ started_at: await page.evaluate((value) => new Date(value).toISOString(), earlier), expected_started_at: effectiveStart })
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
  await page.route(ASK_LIST, route => route.fulfill({ json: [] }))
  // #1535: with a Director key the page reads the team summary for the Supervisor binding. Unknown here: no Supervisor Ask.
  await page.route('**/api/v1/agent-teams/presets/*/summary', route => route.fulfill({ json: { preset_id: 9, supervisor_observation: null } }))
  // #1536: with a Director key the page reads the Mail roster, the scopes and the slots for the verifiers. None here: no verifier Ask.
  await page.route('**/api/v1/agent-mail/team*', route => route.fulfill({ json: { members: [] } }))
  await page.route('**/api/v1/agent-teams/presets/*/github-scopes*', route => route.fulfill({ json: { scopes: [] } }))
  await page.route('**/api/v1/agent-teams/presets/*', route => route.fulfill({ json: { id: 9, slots: [] } }))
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

const APP = 'o/app'
const DOCS = 'o/documentation-campaign-reference-and-examples'
const fixtureRows = [
  {
    repo: APP, issues: 6, complete: true, reason: null,
    issue_count: metric('issues_in_scope', 6, { sample_count: 6 }),
    merged: metric('merged', 5, { sample_count: 6 }),
    item_time: metric('median_item_time_seconds', 1800, {
      counting_unit: 'second', sample_count: 4, unknown_count: 1, coverage: 'partial',
      unknown_reasons: ['dispatch_time_not_recorded'],
    }),
    ci_share: metric('ci_item_time_share', 0.2, { counting_unit: 'fraction', sample_count: 4 }),
    top_bottleneck: { state: 'ranked', coverage: 'partial', sample_count: 5,
      stage: stage({ items: 5 }), unknown_reasons: ['attempt_time_not_recorded'] },
  },
  {
    repo: DOCS, issues: 2, complete: true, reason: null,
    issue_count: metric('issues_in_scope', 2, { sample_count: 2 }),
    merged: metric('merged', 0, { sample_count: 2 }),
    item_time: metric('median_item_time_seconds', null, { counting_unit: 'second', sample_count: 0, coverage: 'unavailable' }),
    ci_share: metric('ci_item_time_share', null, { counting_unit: 'fraction', sample_count: 0, coverage: 'unavailable' }),
    top_bottleneck: { state: 'below_thresholds', coverage: 'full', sample_count: 0, stage: null, unknown_reasons: [] },
  },
]
const TWO_REPOSITORIES = {
  ...SNAPSHOT,
  snapshot: { ...SNAPSHOT.snapshot, repositories: fixtureRows, metrics: [metric('issues_in_scope', 8), metric('merged', 5)] },
}
const scopedSnapshot = (row: typeof fixtureRows[number]) => ({
  ...TWO_REPOSITORIES,
  scope: { kind: 'repository', repository: row.repo, team_wide: ['cost', 'size.mail_messages'] },
  snapshot: { ...TWO_REPOSITORIES.snapshot, repositories: [row], metrics: [row.issue_count, row.merged] },
})

for (const [width, theme] of [[1440, 'light'], [390, 'dark']] as const) {
  test(`@active the two-repository comparison and picker work at ${width} px`, async ({ page }) => {
    await page.route(/\/api\/v1\/factory\/campaigns\/41\/snapshot\?repository=/, route => {
      const name = new URL(route.request().url()).searchParams.get('repository')
      const row = fixtureRows.find(repository => repository.repo === name)
      return row ? route.fulfill({ json: scopedSnapshot(row) }) : route.fallback()
    })
    await page.route('**/api/v1/factory/repositories/902', route =>
      route.fulfill({ json: { repository: { github: { owner: 'o', name: 'app' } } } }))
    await open(page, width, theme, TWO_REPOSITORIES, 'analysis')

    const comparison = page.getByRole('table', { name: 'By repository' })
    const measureLabels = ['Issues', 'Merged', 'Item time (median)', 'CI share of item time', 'Top bottleneck']
    if (width === 1440) await expect(comparison.getByRole('columnheader')).toHaveText(['Repository', ...measureLabels])
    await expect(comparison.getByRole('rowheader')).toHaveText([APP, DOCS])
    const app = comparison.getByRole('row', { name: /^o\/app / }).getByRole('cell')
    const docs = comparison.getByRole('row', { name: /^o\/documentation-/ }).getByRole('cell')
    await expect(app).toHaveText([
      /6\s+n = 6 · full coverage/,
      /5\s+n = 6 · full coverage/,
      /30 min\s+n = 4 · partial coverage · 1 unknown · dispatch time not recorded/,
      /20%\s+n = 4 · full coverage/,
      /Waiting for the Leader \(decision\)\s+n = 5 · partial coverage · attempt time not recorded/,
    ], { useInnerText: true })
    await expect(docs).toHaveText([
      /2\s+n = 2 · full coverage/,
      /0\s+n = 2 · full coverage/,
      /Unknown\s+n = 0 · unavailable coverage/,
      /Unknown\s+n = 0 · unavailable coverage/,
      /None above the thresholds\s+n = 0 · full coverage/,
    ], { useInnerText: true })
    if (width === 390) {
      for (const [index, label] of measureLabels.entries()) {
        await expect(app.nth(index).getByText(label, { exact: true })).toBeVisible()
        await expect(docs.nth(index).getByText(label, { exact: true })).toBeVisible()
      }
    }
    await fits(page, page.locator('main'))

    const picker = page.getByRole('combobox', { name: 'Repository', exact: true })
    await expect(picker.locator('option')).toHaveText(['All repositories in this campaign (2)', APP, DOCS])
    // #1571 part 5: the tiles are on Overview and the comparison is on Analysis. The repository stays in the URL when the tab changes.
    await tabLink(page, 'Overview').click()
    const mergedTile = page.getByRole('group', { name: 'Headline' }).getByText('Merged against scope', { exact: true }).locator('..')
    await expect(mergedTile).toContainText('5 of 8')
    await picker.selectOption(DOCS)
    await expect(page).toHaveURL(url => url.searchParams.get('repository') === DOCS)
    await expect(mergedTile).toContainText('0 of 2')
    await expect(page.getByText(/Cost and Agent Mail stay team-wide/)).toBeVisible()
    await tabLink(page, 'Analysis').click()
    await expect(page).toHaveURL(url => url.searchParams.get('repository') === DOCS && url.searchParams.get('tab') === 'analysis')
    await expect(comparison).toHaveCount(0)
    await page.reload()
    await expect(picker).toHaveValue(DOCS)
    await tabLink(page, 'Overview').click()
    await expect(mergedTile).toContainText('0 of 2')

    await picker.selectOption('')
    await expect(page).toHaveURL(url => !url.searchParams.has('repository'))
    await expect(mergedTile).toContainText('5 of 8')
    await tabLink(page, 'Analysis').click()
    await expect(comparison.getByRole('rowheader')).toHaveText([APP, DOCS])

    await page.goto('/insights/retrospectives/41?scope_id=902')
    await expect(page).toHaveURL(url => url.searchParams.get('repository') === APP && !url.searchParams.has('scope_id'))
    await expect(picker).toHaveValue(APP)
    await expect(mergedTile).toContainText('5 of 6')
    await tabLink(page, 'Analysis').click()
    await expect(comparison).toHaveCount(0)
  })
}

test('@active the repository comparison distinguishes unknown rankings and legacy missing measurements', async ({ page }) => {
  const repositories = [
    { ...fixtureRows[0], top_bottleneck: {
      state: 'unknown', coverage: 'unavailable', sample_count: null, stage: null, unknown_reasons: ['ranking_not_recorded'],
    } },
    { repo: DOCS, issues: 2, complete: true, reason: null },
  ]
  await open(page, 1440, 'light', {
    ...TWO_REPOSITORIES, source: 'frozen', frozen_at: TWO_REPOSITORIES.snapshot.as_of,
    campaign: { ...TWO_REPOSITORIES.campaign, status: 'finished' },
    snapshot: { ...TWO_REPOSITORIES.snapshot, repositories },
  }, 'analysis')
  const comparison = page.getByRole('table', { name: 'By repository' })
  const app = comparison.getByRole('row', { name: /^o\/app / }).getByRole('cell')
  const docs = comparison.getByRole('row', { name: /^o\/documentation-/ }).getByRole('cell')
  await expect(app.last()).toHaveText(/Unknown\s+n = unknown · unavailable coverage · ranking not recorded/, { useInnerText: true })
  await expect(docs).toHaveText(Array.from({ length: 5 }, () => /Unknown\s+Not recorded/), { useInnerText: true })
})

test('@active a campaign with one repository does not show a repository comparison', async ({ page }) => {
  await open(page, 1440, 'light', {
    ...TWO_REPOSITORIES,
    snapshot: { ...TWO_REPOSITORIES.snapshot, repositories: [fixtureRows[0]] },
  }, 'analysis')
  await expect(page.getByRole('table', { name: 'By repository' })).toHaveCount(0)
})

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
    // #1571 part 5: each tab fits on its own; #1992: also Quality and Lessons, so no tab panel scrolls sideways at 390 px.
    for (const name of ['Overview', 'Analysis', 'Quality', 'Lessons'] as const) {
      if (name !== 'Overview') await openTab(page, name)
      if (name === 'Analysis') await expect(page.getByRole('region', { name: 'Top bottlenecks' })).toBeVisible()
      const document_ = await page.evaluate(() => ({ s: document.documentElement.scrollWidth, c: document.documentElement.clientWidth }))
      expect(document_.s, `the document does not scroll sideways on ${name}`).toBeLessThanOrEqual(document_.c)
      const panel = await page.locator('main').evaluate(element => ({ s: element.scrollWidth, c: element.clientWidth }))
      expect(panel.s, `the main panel does not scroll sideways on ${name}`).toBeLessThanOrEqual(panel.c)
      const clipped = await page.locator('main').evaluate(root => [...root.querySelectorAll('*')]
        // Text for screen readers is clipped on purpose (sr-only), and a table scroll region scrolls on purpose.
        .filter(element => !element.classList.contains('sr-only') && element.scrollWidth > element.clientWidth + 1
          && getComputedStyle(element).display !== 'inline' && getComputedStyle(element).overflowX !== 'auto')
        .map(element => `${element.tagName}:${(element.textContent ?? '').slice(0, 40)}`))
      expect(clipped, `no clipped text on ${name}`).toEqual([])
      expect(await contrastFailures(page.locator('main'))).toEqual([])
    }
  })
}

// #1541: while finishing, the status from #1530's read, the deadline and the Director's Freeze now.
const FINISHING = { ...SNAPSHOT, campaign: { ...SNAPSHOT.campaign, status: 'finishing' }, finishing: {
  snapshot_taken_at: '2026-11-29T16:40:00', deadline_at: '2026-11-29T18:40:00', views: [
    { role: 'leader', name: 'L1', answered: true, status: 'answered' },
    { role: 'supervisor', name: 'Supervisor', answered: false, status: 'pending' },
    { role: 'verifier', name: 'V1', answered: true, status: 'answered' },
    { role: 'verifier', name: 'the-release-candidate-integration-reviewer-long-name', answered: false, status: 'pending' }] } }
const FREEZE = /\/api\/v1\/agent-teams\/campaigns\/41\/finish\/freeze-now$/

test('@active the Director freezes a finishing campaign at once, after the status shows who has not answered', async ({ page }) => {
  await open(page, 1440, 'light', FINISHING)
  const status = page.getByRole('status', { name: 'Finishing' })
  await expect(status).toContainText('2 of 4 views received. The page freezes when Supervisor and the-release-candidate-integration-reviewer-long-name answer, or at')
  await expect(status.getByRole('listitem')).toHaveText(['L1 (Leader): answered', 'Supervisor (Supervisor): pending',
    'V1 (Verifier): answered', 'the-release-candidate-integration-reviewer-long-name (Verifier): pending'])
  await expect(page.getByRole('button', { name: /^Freeze now/ })).toHaveCount(0)
  let key: string | null = null
  await page.route(FREEZE, async (route) => {
    key = route.request().headers()['x-synth-city-operator-token'] ?? null
    await route.fulfill({ json: { campaign_id: 41 } })
  })
  await enterDirectorKey(page)
  await page.getByRole('button', { name: 'Freeze now…' }).click()
  const dialog = page.getByRole('alertdialog', { name: 'Freeze now?' })
  await expect(dialog).toContainText('The snapshot freezes at once. 2 requests unanswered: Supervisor and the-release-candidate-integration-reviewer-long-name.')
  expect(key).toBeNull()
  await dialog.getByRole('button', { name: 'Freeze now' }).click()
  await expect(page.getByRole('status', { name: 'Freeze now', exact: true })).toContainText('Frozen: the snapshot is final.')
  expect(key).toBe(DIRECTOR_KEY)
})

test('@active a refused Freeze now shows the server\'s reason', async ({ page, guard }) => {
  await open(page, 1440, 'dark', FINISHING)
  guard.expectStatus('POST', FREEZE, 403)
  await page.route(FREEZE, route => route.fulfill({ status: 403,
    json: { detail: { code: 'director_action_not_via_mail', message: 'Director actions are not available through Mail.' } } }))
  await enterDirectorKey(page)
  await page.getByRole('button', { name: 'Freeze now…' }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Freeze now' }).click()
  await expect(page.getByRole('alert').filter({ hasText: 'Freeze now was refused' }))
    .toContainText('Freeze now was refused: Director actions are not available through Mail.')
})

for (const [width, theme] of [[1440, 'light'], [1440, 'dark'], [390, 'light'], [390, 'dark']] as [number, Theme][]) {
  test(`@active the finishing status and the Freeze now confirmation fit ${width} px in the ${theme} theme`, async ({ page }) => {
    await open(page, width, theme, FINISHING)
    await page.route(FREEZE, route => route.abort())
    await enterDirectorKey(page)
    await expect(page.getByRole('status', { name: 'Finishing' })).toBeVisible()
    await fits(page, page.locator('main'))
    await page.getByRole('button', { name: 'Freeze now…' }).click()
    const dialog = page.getByRole('alertdialog', { name: 'Freeze now?' })
    await expect(dialog).toBeVisible()
    await fits(page, dialog)
  })
}

// #1537: the Director records a lesson from an answered ask. The card then shows it; a frozen page lists it in Lessons.
const LESSON = /\/api\/v1\/agent-teams\/campaigns\/41\/asks\/10\/lesson$/
const LONG = 'the-release-candidate-integration-reviewer-long-name'
const answered = (over = {}) => ({ id: 10, campaign_id: 41, role: 'verifier', agent_key: 'member:3', agent_label: LONG, status: 'answered',
  director_question: null, created_at: '2026-11-29T14:05:00', referenced_version_id: 7, referenced_version: 3, page_link: '/x',
  calculation_version: 'v13', current_version_id: 9, version_changed: true, stale: true, metrics_unchanged: false, state: 'known', unknown_reason: null,
  reply: { id: 1010, body: `The queue was the limit: ${'x'.repeat(120)}`, created_at: '2026-11-29T14:11:00', snapshot_version_id: 7 }, lesson: null, ...over })
const withAsks = async (page: import('@playwright/test').Page, list: () => object[]) => {
  await page.route(ASK_LIST, route => route.fulfill({ json: list() }))
  await page.getByRole('button', { name: 'Refresh' }).click()
}

test('@active the Director records a lesson from an answered ask, and the card shows it', async ({ page }) => {
  await open(page, 1280, 'light', SNAPSHOT, 'lessons')
  let list = [answered()]
  await withAsks(page, () => list)
  let sent: { body: unknown; key: string | null } | null = null
  await page.route(LESSON, async (route) => {
    sent = { body: route.request().postDataJSON(), key: route.request().headers()['x-synth-city-operator-token'] ?? null }
    list = [answered({ lesson: { id: 2001, text: 'Split the e2e queue.', created_at: '2026-11-29T14:30:00', snapshot_version_id: 7 } })]
    await route.fulfill({ json: list[0] })
  })
  await enterDirectorKey(page)
  const card = page.getByRole('article', { name: `${LONG}'s view` })
  await card.getByRole('button', { name: 'Record a lesson…' }).click()
  const dialog = page.getByRole('dialog', { name: 'Record a lesson' })
  await expect(dialog).toContainText('Stale: the pinned snapshot is out of date. The lesson is recorded against snapshot version 3.')
  await dialog.getByLabel('Lesson').fill('Split the e2e queue.')
  await dialog.getByRole('button', { name: 'Record' }).click()
  await expect(dialog).toBeHidden()
  await expect(card).toContainText('Lesson recorded')
  await expect(card).toContainText('Split the e2e queue.')
  await expect(card.getByRole('button', { name: 'Record a lesson…' })).toHaveCount(0)
  expect(sent).toEqual({ body: { text: 'Split the e2e queue.' }, key: DIRECTOR_KEY })
})

test('@active a frozen page lists the recorded lesson and offers no Record a lesson', async ({ page }) => {
  const FROZEN = { ...SNAPSHOT, source: 'frozen', frozen_at: '2026-11-29T16:00:00', snapshot_version: 4,
    campaign: { ...SNAPSHOT.campaign, status: 'finished', finished_at: '2026-11-29T15:00:00' },
    snapshot: { ...SNAPSHOT.snapshot, calculation_version: 'campaign-snapshot-v13', lessons: { changes: [], change_coverage: 'full',
      timing_coverage: 'full', timing_unknown_reasons: [], unacted_suggestions: [{ id: 2001, text: 'Split the e2e queue.' }], views: [] } } }
  // The key is entered on the live page: a frozen page offers no key entry. The next read is the frozen one.
  await open(page, 1280, 'dark', SNAPSHOT, 'lessons')
  await enterDirectorKey(page)
  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: FROZEN }))
  await withAsks(page, () => [answered()])
  await expect(page.getByRole('region', { name: 'Lessons' })).toContainText('Split the e2e queue.')
  await expect(page.getByRole('article', { name: `${LONG}'s view` })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Record a lesson…' })).toHaveCount(0)
})

for (const [width, theme] of [[1280, 'light'], [1280, 'dark'], [390, 'light'], [390, 'dark']] as [number, Theme][]) {
  test(`@active the agents' views with Record a lesson, and its dialog, fit ${width} px in the ${theme} theme`, async ({ page }) => {
    await open(page, width, theme, SNAPSHOT, 'lessons')
    await withAsks(page, () => [answered()])
    await page.route(LESSON, route => route.abort())
    await enterDirectorKey(page)
    const region = page.getByRole('region', { name: "Agents' views" })
    await region.getByRole('button', { name: 'Record a lesson…' }).click()
    const dialog = page.getByRole('dialog', { name: 'Record a lesson' })
    await expect(dialog.getByLabel('Lesson')).toBeVisible()
    await fits(page, dialog)
    await page.keyboard.press('Escape')
    await expect(dialog).toBeHidden()
    await fits(page, region)
  })
}

// #1992: the cap reads the rendered height, so one long wrapped paragraph is capped too, at 390 px, and opens fully.
test('@active at 390 px a long wrapped reply is capped with Show more on Lessons and opens fully', async ({ page }) => {
  await open(page, 390, 'light', SNAPSHOT, 'lessons')
  const paragraph = `The queue held ${'every item behind the previous review, '.repeat(27)}until the end.` // about 1,090 characters
  await withAsks(page, () => [answered({ reply: { id: 1010, body: `## Why\n\n${paragraph}`, created_at: '2026-11-29T14:11:00', snapshot_version_id: 7 } })])
  const card = page.getByRole('article', { name: `${LONG}'s view` })
  const more = card.getByRole('button', { name: 'Show more' })
  await expect(more).toBeVisible()
  await expect(more).toHaveAttribute('aria-expanded', 'false')
  const text = page.locator(`[id="${await more.getAttribute('aria-controls')}"]`)
  const capped = (await text.boundingBox())!.height
  expect(capped, 'the reply is clipped near twelve lines').toBeLessThanOrEqual(290)
  await more.click()
  await expect(card.getByRole('button', { name: 'Show less' })).toHaveAttribute('aria-expanded', 'true')
  expect((await text.boundingBox())!.height, 'the whole reply opens').toBeGreaterThan(capped)
  await expect(card.getByText('until the end.', { exact: false })).toBeVisible()
  await fits(page, card)
})

// #1536, V1 of #1553: a long verifier name stays inside its Ask button, and the button inside its card, also for Ask again.
const LONG_VERIFIER = 'V2 Release Candidate Integration and Deployment Verification Reviewer'
const verifierAsk = {
  id: 30, campaign_id: 41, role: 'verifier', agent_key: 'member:4', agent_label: LONG_VERIFIER, status: 'answered', director_question: 'Why?',
  created_at: '2026-11-28T14:05:00', referenced_version_id: 7, referenced_version: 3, page_link: '/x', calculation_version: 'v12', current_version_id: 7,
  version_changed: false, stale: false, metrics_unchanged: true, state: 'known', unknown_reason: null, lesson: null,
  reply: { id: 1030, body: 'The queue was the limit.', created_at: '2026-11-28T14:11:00', snapshot_version_id: 7 },
}
for (const [width, theme] of [[1280, 'light'], [1280, 'dark'], [390, 'light'], [390, 'dark']] as [number, Theme][]) {
  test(`@active a long verifier name wraps inside the Ask button and its card at ${width} px in the ${theme} theme`, async ({ page }) => {
    await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
    await useTheme(page, theme)
    const members = [
      { id: 3, display_name: 'V1 Short', role: 'verifier', team_preset_id: 9, team_slot_id: 3 },
      { id: 4, display_name: LONG_VERIFIER, role: 'verifier', team_preset_id: 9, team_slot_id: 4 },
    ]
    await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: SNAPSHOT }))
    await page.route(ASK_LIST, route => route.fulfill({ json: [verifierAsk] }))
    await page.route('**/api/v1/agent-teams/presets/*/summary', route => route.fulfill({ json: { preset_id: 9, supervisor_observation: null } }))
    await page.route('**/api/v1/agent-mail/team*', route => route.fulfill({ json: { members } }))
    await page.route('**/api/v1/agent-teams/presets/*/github-scopes*', route => route.fulfill({ json: { scopes: [] } }))
    await page.route('**/api/v1/agent-teams/presets/*', route => route.fulfill({ json: { id: 9, slots: [{ id: 3, role: 'verifier', enabled: true }, { id: 4, role: 'verifier', enabled: true }] } }))
    await page.goto('/insights/retrospectives/41?tab=lessons')
    await enterDirectorKey(page)
    const again = page.getByRole('button', { name: `Ask ${LONG_VERIFIER} again`, exact: true })
    await expect(again).toBeVisible()
    await expect(page.getByRole('button', { name: 'Ask V1 Short', exact: true })).toBeVisible()
    for (const button of await page.getByRole('region', { name: "Agents' views" }).getByRole('button', { name: /^Ask / }).all()) {
      const box = await button.boundingBox()
      const card = await button.locator('xpath=ancestor::article[1]').boundingBox()
      expect(box && card, 'the button and its card are laid out').toBeTruthy()
      expect(box!.x, 'left edge inside the card').toBeGreaterThanOrEqual(card!.x - 0.5)
      expect(box!.x + box!.width, 'right edge inside the card').toBeLessThanOrEqual(card!.x + card!.width + 0.5)
      expect(await button.evaluate(el => el.scrollWidth <= el.clientWidth + 1), 'the label is not clipped').toBe(true)
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), 'the page does not scroll sideways').toBe(true)
    expect(await contrastFailures(page.getByRole('region', { name: "Agents' views" }))).toEqual([])
  })
}

// #1571 part 6: the tab strip and the CI page work by keyboard, with a visible focus mark on the link that Enter activates, at 390 px.
const tabTo = async (page: import('@playwright/test').Page, target: import('@playwright/test').Locator) => {
  for (let presses = 0; presses < 80; presses++) {
    if (await target.evaluate(element => element === document.activeElement)) break
    await page.keyboard.press('Tab')
  }
  await expect(target, 'Tab reaches the link').toBeFocused()
  const mark = await target.evaluate(element => {
    const style = getComputedStyle(element)
    return { outline: style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0, ring: style.boxShadow !== 'none' && style.boxShadow !== '' }
  })
  expect(mark.outline || mark.ring, 'the focused link shows a focus mark').toBe(true)
  await expect(target).toBeInViewport()
}
test('@active at 390 px the tab strip and the CI page work by keyboard with visible focus', async ({ page }) => {
  await open(page, 390, 'dark', WITH_CI)
  await expectKeyboardReachable(page, page.getByRole('navigation', { name: 'Campaign sections' }), 4)
  await tabTo(page, tabLink(page, 'Quality'))
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(/\?tab=quality$/)
  await tabTo(page, page.getByRole('region', { name: 'CI' }).getByRole('link', { name: 'All CI checks ›' }))
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(/\/insights\/retrospectives\/41\/ci$/)
  await expect(page.getByRole('list', { name: 'Required checks' })).toBeVisible()
  await expectKeyboardReachable(page, page.locator('main'), 3)
})

// #1571 part 7b (#1848): at 1440x900 on the v4.4 campaign the Analysis tab is at most about four screens, and Show all opens the
// whole list of changes by keyboard with focus on the button.
test('@active at 1440 px the Analysis tab is about four screens, and Show all opens the changes by keyboard', async ({ page }) => {
  await open(page, 1440, 'light', { ...v44, snapshot: { ...v44.snapshot, reviews: REVIEWS } })
  for (const width of [1440, 390]) {
    if (width !== 1440) {
      await page.setViewportSize({ width, height: 844 })
      await page.goto('/insights/retrospectives/41?tab=analysis')
    }
    await openTab(page, 'Analysis')
    if (width === 1440) {
      const screens = await page.locator('main').evaluate(element => element.scrollHeight / element.clientHeight)
      expect(screens, 'Analysis is at most 4.1 screens').toBeLessThanOrEqual(4.1)
    }
    const summary = page.getByText('Review rounds and first-pass acceptance', { exact: true })
    const reviews = page.getByRole('table', { name: 'Review rounds by size band' })
    await expect(reviews).toBeHidden()
    await summary.focus()
    await page.keyboard.press('Enter')
    const overall = reviews.getByRole('row').filter({ hasText: 'Overall' })
    await expect(overall).toContainText('1 of 3 (33.3%)')
    await expect(reviews.getByRole('columnheader', { name: 'Unknown review evidence' })).toBeVisible()
    await expect(overall.getByRole('cell').nth(1)).toHaveText('1')
    await expect(reviews.getByRole('row').filter({ hasText: 'Over 400' })).toContainText('Cause not recorded · 2')
    await expect(reviews.getByRole('row').filter({ hasText: 'Unknown' }).getByRole('cell').first()).toHaveText('1')
    expect(await page.locator('main').evaluate(element => element.scrollWidth)).toBeLessThanOrEqual(
      await page.locator('main').evaluate(element => element.clientWidth),
    )
    await summary.focus()
    await page.keyboard.press('Enter')
    await expect(reviews).toBeHidden()
    const changes = page.getByRole('list', { name: 'Changes' }).getByRole('listitem')
    await expect(changes).toHaveCount(3)
    // The focused button stays inside the visible part of the scroll panel (main), as the list opens and closes.
    const inPanel = async (button: import('@playwright/test').Locator) => {
      const fits = await button.evaluate(element => {
        const box = element.getBoundingClientRect()
        const panel = document.querySelector('main')!.getBoundingClientRect()
        return box.top >= panel.top && box.bottom <= panel.bottom
      })
      expect(fits, `the focused button is inside the visible panel at ${width} px`).toBe(true)
    }
    const showAll = page.getByRole('button', { name: /^Show all \d+ changes$/ })
    await showAll.focus()
    await inPanel(showAll)
    await page.keyboard.press('Enter')
    await expect(changes).toHaveCount(11)
    const showFewer = page.getByRole('button', { name: 'Show fewer' })
    await expect(showFewer).toBeFocused()
    await inPanel(showFewer)
    await page.keyboard.press('Enter')
    await expect(changes).toHaveCount(3)
    await expect(showAll).toBeFocused()
    await inPanel(showAll)
  }
  // #1883, #1854: a v20 snapshot. Each marker carries two shown stages and the CI share, and Flow its disclosed limits and the
  // queue before dispatch with all four parts of its split; the ranking leads with the free-builder wait (#1853). Analysis
  // stays within the same target at 1440 px, and nothing scrolls sideways at 390 px with every change and the queue open.
  const side = (minutes: number) => ({ items: 6, median_seconds: minutes * 60, coverage: 'full', unknown_reasons: [] })
  const unrecorded = { items: 0, median_seconds: null, coverage: 'unavailable', unknown_reasons: ['stage_not_recorded'] }
  const whole = v44.snapshot.bottlenecks.whole_campaign
  const builderFree = { ...whole.stages[0], key: 'builder-free', group: 'waiting', stage: 'dispatch_builder_free',
    actor: 'dispatch', credited_seconds: 90_000, share: 0.31, items: 40, median_seconds: 1800, small_sample: false }
  const v19 = { ...v44, snapshot: { ...v44.snapshot, reviews: REVIEWS,
    bottlenecks: { ...v44.snapshot.bottlenecks, whole_campaign: { ...whole, stages: [builderFree, ...whole.stages] } },
    flow: {
    ...v44.snapshot.flow,
    marker_limits: ['required_check_changes_not_marker_sources', 'decision_waits_share_pause_overlap'],
    queued: { items: 40, median_seconds: 10_800, p85_seconds: 36_000, small_sample: false, open: 3, unknown: 2,
      coverage: 'partial', unknown_reasons: ['before_lease_coverage'],
      basis: 'from admission (the later of the campaign start and item creation) to the first dispatch; outside item time',
      split: { at_limit_seconds: 216_000, below_limit_seconds: 90_000, paused_seconds: 14_400, unknown_seconds: 28_800,
        unknown_reasons: ['before_lease_coverage', 'lease_start_not_recorded'] } },
    markers: v44.snapshot.flow.markers.map(marker => ({ ...marker,
      stages: [
        { stage: 'review', before: side(42), after: side(18), changed: true, mapped: true, shown: true },
        { stage: 'required_check', before: side(12), after: side(11), changed: false, mapped: false, shown: false },
        { stage: 'decision', before: side(35), after: side(9), changed: true, mapped: false, shown: true },
        { stage: 'rework', before: unrecorded, after: unrecorded, changed: false, mapped: false, shown: false },
      ],
      ci_share: { before: { items: 6, share: 0.21, coverage: 'full', unknown_reasons: [] },
        after: { items: 6, share: 0.34, coverage: 'partial', unknown_reasons: [] } } })) } } }
  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: v19 }))
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
    await page.goto('/insights/retrospectives/41?tab=analysis')
    await openTab(page, 'Analysis')
    const summaries = page.getByText(/^Stage waits and CI share \(3\)$/)
    await expect(summaries).toHaveCount(3)
    if (width === 1440) {  // the default view: the stage waits wait behind their closed details controls
      const screens = await page.locator('main').evaluate(element => element.scrollHeight / element.clientHeight)
      expect(screens, 'Analysis on a v20 snapshot is at most 4.1 screens').toBeLessThanOrEqual(4.1)
      const firstChange = page.getByRole('list', { name: 'Changes' }).getByRole('listitem').first()
      const copyEvidence = firstChange.getByRole('button', { name: 'Copy evidence' })
      await tabTo(page, copyEvidence)
      await page.keyboard.press('Enter')
      await expect(firstChange.getByRole('status')).toHaveText('Copied')
      const [copied] = await page.evaluate(() => (window as unknown as { __copied: string[] }).__copied)
      expect(copied.split('\n')).toEqual(expect.arrayContaining([
        'Review · median 42 min → 18 min (n 6 → 6) · coverage full → full',
        'Required checks · median 12 min → 11 min (n 6 → 6) · coverage full → full',
        'Decisions · median 35 min → 9 min (n 6 → 6) · coverage full → full',
        'Rework · not recorded (stage not recorded) · n 0 → 0 · coverage unavailable → unavailable',
        'CI share · 21% → 34% (observed, partial coverage) (n 6 → 6) · coverage full → partial',
        'Mapped stage · Review',
        'Required-check changes are not recorded as change markers yet.',
        'A decision wait shares any overlap with a pause.',
      ]))
      await summaries.first().click()
      await expect(page.getByText('Review · median 42 min → 18 min (n 6 → 6)').first()).toBeVisible()
      await expect(page.getByText('CI share · 21% → 34% (observed, partial coverage) (n 6 → 6)').first()).toBeVisible()
      await page.getByText(/^Queued before dispatch · median 3 h · p85 10 h · n 40/).click()
      await expect(page.getByRole('list', { name: 'Queue split' }).getByRole('listitem')).toHaveText([
        'At the dispatch limit · 2 d 12 h', 'Below the limit (a builder was free) · 25 h', 'Paused · 4 h',
        /^Unknown · 8 h \(/])
    } else {  // every change, every details control and the queue open: nothing scrolls sideways
      await page.getByText(/^Queued before dispatch/).click()
      await page.getByRole('button', { name: /^Show all \d+ changes$/ }).click()
      await expect(summaries).toHaveCount(11)
      for (const summary of await summaries.all()) await summary.click()
      await expect(page.getByText('Review · median 42 min → 18 min (n 6 → 6)')).toHaveCount(11)
      expect(await page.locator('main').evaluate(element => element.scrollWidth)).toBeLessThanOrEqual(
        await page.locator('main').evaluate(element => element.clientWidth),
      )
    }
  }
})

test('@active only the free-builder wait ranks, with at-limit time by configured slots at both widths', async ({ page }) => {
  const builderFree = stage({ key: 'builder-free', stage: 'dispatch_builder_free', actor: 'dispatch',
    credited_seconds: 90_000, share: 0.75, items: 40, median_seconds: 1800 })
  const withQueue = (atLimitSeconds: number) => ({
    ...v44, snapshot: { ...v44.snapshot,
      bottlenecks: { ...v44.snapshot.bottlenecks,
        whole_campaign: { ...v44.snapshot.bottlenecks.whole_campaign, credited_seconds: 120_000, stages: [builderFree] } },
      flow: { ...v44.snapshot.flow, queued: {
        items: 40, median_seconds: 10_800, p85_seconds: 36_000, open: 3, unknown: 2, small_sample: false,
        coverage: 'partial', unknown_reasons: ['before_lease_coverage'],
        split: { at_limit_seconds: atLimitSeconds, below_limit_seconds: 90_000, paused_seconds: 14_400,
          unknown_seconds: 28_800, unknown_reasons: ['before_lease_coverage'] },
      } },
    },
  })
  await open(page, 1440, 'light', withQueue(216_000))
  const size = page.getByRole('region', { name: 'Size' })
  const configuredSlots = size.getByText('Configured slots', { exact: true }).locator('..')
  const top = page.getByRole('region', { name: 'Top bottlenecks' })
  const mainFits = () => page.locator('main').evaluate(el => el.scrollWidth <= el.clientWidth)
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: width === 1440 ? 900 : 844 })
    await openTab(page, 'Overview')
    await expect(configuredSlots.getByText('7 · includes disabled slots')).toBeVisible()
    await expect(configuredSlots.getByText('Recorded queue time at the dispatch limit · 2 d 12 h')).toBeVisible()
    expect(await mainFits()).toBe(true)
    await openTab(page, 'Analysis')
    const ranked = top.getByRole('article')
    await expect(ranked).toHaveCount(1)
    await expect(ranked.first().getByRole('heading')).toContainText('Waiting for dispatch (a builder was free)')
    await expect(top).not.toContainText('2 d 12 h')
    expect(await mainFits()).toBe(true)
  }

  await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: withQueue(0) }))
  await page.goto('/insights/retrospectives/41')
  await expect(configuredSlots.getByText('Recorded queue time at the dispatch limit · 0 min')).toBeVisible()
})

// #1571 part 7a (#1839): at 1440x900 on the v4.4 campaign the headline tiles and the Size section are in the first screen. The
// Recording notice stays behind the coverage line, and Enter opens it.
test('@active at 1440 px the tiles and Size are in the first screen, and the Recording notice opens by keyboard', async ({ page }) => {
  await open(page, 1440, 'light', {
    ...v44,
    snapshot: {
      ...v44.snapshot,
      size: {
        ...v44.snapshot.size,
        pull_line_sizes: [
          { artifact: 'o/r/pull/42', all_lines: 2030, counted_lines: 30, excluded_lines: 2000, filtered: true },
          { artifact: 'o/r/pull/43', all_lines: 5370, counted_lines: 5370, excluded_lines: null, filtered: false },
        ],
      },
    },
  })
  await expect(page.getByRole('group', { name: 'Headline' })).toBeInViewport({ ratio: 1 })
  await expect(page.getByRole('heading', { name: 'Size', exact: true })).toBeInViewport({ ratio: 1 })
  const summary = page.locator('summary', { hasText: /^Coverage: / })
  const notice = page.getByRole('note')
  await expect(notice).toBeHidden()
  await summary.focus()
  await page.keyboard.press('Enter')
  await expect(notice).toBeVisible()
  await expect(notice).toContainText('Recording began during this campaign')
  const excluded = page.getByText('2000 lines excluded', { exact: false })
  await expect(excluded).toBeHidden()
  await page.locator('summary', { hasText: 'Pull request line counts' }).click()
  await expect(excluded).toBeVisible()
  await expect(page.getByText('Not filtered', { exact: false })).toBeVisible()
})

// #1924 (#1580 part 4b-ii): the geometry gates with the Tests tile in the Headline group (the Supervisor's criteria, 44695). At
// 1440x900 the whole Size heading fits within 900 px and Analysis is at most 4.1 screens (#1848). At 390 px the Size heading moves
// down by at most the tile's height (80 px) compared with the same snapshot without suite growth, Analysis is not longer, and the
// page does not scroll sideways.
test('@active the Tests tile keeps the geometry gates at 1440 px and at 390 px', async ({ page }) => {
  const without = { ...v44, snapshot: { ...v44.snapshot, reviews: REVIEWS } }
  const withTile = { ...without, snapshot: { ...without.snapshot, ci: { ...v44.snapshot.ci, suite_growth: growth.synth_city } } }
  const measure = async (body: object, width: number, height: number) => {
    await page.setViewportSize({ width, height })
    await page.route('**/api/v1/factory/campaigns/41/snapshot', route => route.fulfill({ json: body }))
    await page.goto('/insights/retrospectives/41')
    await expect(page.getByRole('group', { name: 'Headline' })).toBeVisible()
    const heading = await page.getByRole('heading', { name: 'Size', exact: true }).boundingBox()
    await openTab(page, 'Analysis')
    const screens = await page.locator('main').evaluate(element => element.scrollHeight / element.clientHeight)
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    return { sizeBottom: heading!.y + heading!.height, screens, overflow }
  }
  await open(page, 1440, 'light', withTile)
  await expect(page.getByRole('group', { name: /^Tests: / })).toContainText('+1,662 (+28.9%)')
  const wide = await measure(withTile, 1440, 900)
  expect(wide.sizeBottom, 'the whole Size heading fits within 900 px at 1440 px').toBeLessThanOrEqual(900)
  expect(wide.screens, 'Analysis is at most 4.1 screens').toBeLessThanOrEqual(4.1)
  const before = await measure(without, 390, 844)
  const after = await measure(withTile, 390, 844)
  expect(after.sizeBottom - before.sizeBottom, 'the Size heading moves down by at most the tile height at 390 px').toBeLessThanOrEqual(80)
  expect(after.screens, 'Analysis is not longer at 390 px').toBeLessThanOrEqual(before.screens)
  expect(after.overflow, 'the page does not scroll sideways at 390 px').toBe(0)
})
