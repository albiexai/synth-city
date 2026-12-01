import type { Page, Route } from '@playwright/test'
import campaignPage from '../../tests/fixtures/campaign/v44-campaign-page.json' with { type: 'json' }
import askListRoute from '../../tests/fixtures/factory/campaign-asks-route.json' with { type: 'json' }
import { expect, test } from '../support/guard'

// #1823 (#1579 part 7a) and #1826 (part 8a): the empty, loading and error states of the Overview, Work, the item page,
// Repositories and the campaign retrospective, and the missing team, at desktop and phone widths. Each screen shows its main read through ReadStatus: "Loading…" until the first answer, and after a
// failed read an alert with the server's message and "Retrying…" (the retry waits 30 s, longer than a step). The item
// page has no empty list; its empty case is a missing item, which says "does not exist" with the way back to Work.
// The campaign page says "Reading the campaign snapshot…" instead. The e2e seed has no campaign, so its snapshot is
// the v4.4 campaign's (campaign 1). The Teams loading and error states are #1833. Partial data and the large dataset
// are #1824 and #1827.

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
  {
    name: 'Repositories', route: '/repositories', read: /\/api\/v1\/factory\/repositories$/,
    loading: { name: 'Repositories', exact: true },
    data: (page: Page) => page.getByRole('table', { name: 'Repositories that Synth City watches' }),
  },
  {
    name: 'Campaign retrospective', route: '/insights/retrospectives/1', read: /\/api\/v1\/factory\/campaigns\/1\/snapshot(\?|$)/,
    loadingText: 'Reading the campaign snapshot…',
    answer: campaignPage,
    data: (page: Page) => page.getByRole('group', { name: 'Headline' }),
  },
] as const satisfies readonly {
  name: string; route: string; read: RegExp; data: (page: Page) => ReturnType<Page['locator']>
  loading?: { name: string; exact: boolean } | { name: RegExp }; loadingText?: string; answer?: object
}[]

/** The campaign page reads its asks once it has a snapshot; the seed has none for campaign 1. */
const NO_ASKS = `**${askListRoute.path.replace('{campaign_id}', '1')}`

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
      const answer = 'answer' in screen ? screen.answer : undefined
      const hold = async (route: Route) => {
        arrived()
        await held
        await (answer ? route.fulfill({ json: answer }) : route.continue())
      }
      const loadingText = 'loadingText' in screen ? screen.loadingText : 'Loading…'
      await page.route(screen.read, hold)
      await page.route(NO_ASKS, route => route.fulfill({ json: [] }))
      await page.goto(screen.route)
      await requested
      if ('loading' in screen) await expect(page.getByRole('heading', screen.loading).first()).toBeVisible()
      await expect(page.locator('main').getByText(loadingText, { exact: true })).toBeVisible()
      await expect(screen.data(page)).toHaveCount(0)
      await expectNoSidewaysScroll(page)
      release()
      await expect(screen.data(page).first()).toBeVisible()
      await expect(page.locator('main').getByText(loadingText, { exact: true })).toHaveCount(0)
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

test('@active an empty factory, list or campaign says so, and a missing item, campaign or team says so, each with a way on', async ({ page, guard }) => {
  const [overview, work, , repositories, campaign] = SCREENS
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

  // Repositories with nothing watched: the results say so and offer to add one, in the same sentence.
  const noRepositories = await emptied(page, '/api/v1/factory/repositories', body => {
    Object.assign(body, { repositories: [], total: 0, has_more: false, next_cursor: null })
  })
  await atEachWidth(page, repositories.name, async () => {
    await page.route(repositories.read, noRepositories)
    await page.goto(repositories.route)
    const empty = page.locator('main p').filter({ hasText: /^No watched repositories match\.\s*Add a repository$/ })
    await expect(empty).toBeVisible()
    await expect(empty.getByRole('link', { name: 'Add a repository', exact: true })).toHaveAttribute('href', '/repositories/new')
    await expect(page.locator('main').getByText(/0 loaded \/ 0 matching/)).toBeVisible()
    await expect(repositories.data(page)).toHaveCount(0)
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // A campaign without a snapshot says that it has none, not zeros.
  const noSnapshot = (route: Route) => route.fulfill({ json: { ...campaignPage, snapshot: null, reason: 'no_snapshot' } })
  await atEachWidth(page, `${campaign.name} without a snapshot`, async () => {
    await page.route(campaign.read, noSnapshot)
    await page.goto(campaign.route)
    await expect(page.locator('main').getByText('No snapshot is available for this campaign: no snapshot recorded.', { exact: true })).toBeVisible()
    await expect(campaign.data(page)).toHaveCount(0)
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // A campaign that is not there says so once, with the way back to Retrospectives.
  const missingCampaign = /\/api\/v1\/factory\/campaigns\/99999\/snapshot(\?|$)/
  guard.expectStatus('GET', missingCampaign, 404)
  let campaignLoaded = false
  await atEachWidth(page, 'Missing campaign', async () => {
    if (!campaignLoaded) {
      const answered = page.waitForResponse(response => missingCampaign.test(response.url()) && response.status() === 404)
      await page.goto('/insights/retrospectives/99999')
      await answered
      campaignLoaded = true
    }
    const main = page.locator('main')
    await expect(main.getByText('This campaign does not exist.', { exact: true })).toHaveCount(1)
    await expect(main.getByRole('link', { name: 'Back to Retrospectives' })).toHaveAttribute('href', '/insights/retrospectives')
    await expect(campaign.data(page)).toHaveCount(0)
    await expect(main).not.toContainText(/404|resource_not_found/)
    await expectNoSidewaysScroll(page)
  })

  // A team that is not there, once the team list has answered (while it loads the page says "Loading teams…", see the Teams test below).
  let teamLoaded = false
  await atEachWidth(page, 'Missing team', async () => {
    if (!teamLoaded) {
      const listed = page.waitForResponse(response => /\/api\/v1\/agent-teams\/presets$/.test(response.url()) && response.status() === 200)
      await page.goto('/teams/99999')
      await listed
      await page.waitForLoadState('networkidle')
      teamLoaded = true
    }
    const main = page.locator('main')
    await expect(main.getByText('This team does not exist. Select a team from the list.', { exact: true })).toHaveCount(1)
    await expect(main.locator('header[aria-label^="Team:"]')).toHaveCount(0)
    await expectNoSidewaysScroll(page)
  })
})

// #1833: the Teams page says "Loading teams…" while the list is read, shows a failed read as an alert with Retry (never as
// "No teams saved."), and says "No teams saved." only when a read answered with no teams.
test('@active the Teams page shows loading, a failed read with Retry, and the true empty state', async ({ page, guard }) => {
  const read = /\/api\/v1\/agent-teams\/presets$/
  const strip = page.getByRole('navigation', { name: 'Saved teams' })
  const noTeams = page.locator('main').getByText('No teams saved.', { exact: true })
  guard.expectStatus('GET', read, 503)

  await atEachWidth(page, 'Teams loading', async () => {
    let release!: () => void
    const held = new Promise<void>(resolve => { release = resolve })
    let arrived!: () => void
    const requested = new Promise<void>(resolve => { arrived = resolve })
    await page.route(read, async route => { arrived(); await held; await route.continue() })
    await page.goto('/teams')
    await requested
    await expect(page.locator('main').getByText('Loading teams…', { exact: true })).toBeVisible()
    await expect(noTeams).toHaveCount(0)
    await expect(page.locator('main').getByText('Select or create a team.', { exact: true })).toHaveCount(0)
    await expectNoSidewaysScroll(page)
    release()
    await expect(strip.getByRole('button').first()).toBeVisible()
    await expect(page.locator('main').getByText('Loading teams…', { exact: true })).toHaveCount(0)
    await page.unrouteAll({ behavior: 'wait' })
  })

  await atEachWidth(page, 'Teams read fails, then Retry', async () => {
    const message = 'Teams read unavailable'
    await page.route(read, route => route.fulfill({ status: 503, json: { detail: { code: 'e2e_unavailable', message } } }))
    const failed = page.waitForResponse(response => read.test(response.url()) && response.status() === 503)
    await page.goto('/teams')
    await failed
    const alert = page.locator('main').getByRole('alert').filter({ hasText: message })
    await expect(alert).toBeVisible()
    await expect(noTeams).toHaveCount(0)
    await expect(strip.getByRole('button')).toHaveCount(0)
    await expectNoSidewaysScroll(page)
    // Retry reads again, now with the real answer, and the roster appears.
    await page.unrouteAll({ behavior: 'wait' })
    await alert.getByRole('button', { name: 'Retry' }).click()
    await expect(strip.getByRole('button').first()).toBeVisible()
    await expect(alert).toHaveCount(0)
  })

  const noPresets = await emptied(page, '/api/v1/agent-teams/presets', body => { body.presets = [] })
  await atEachWidth(page, 'Teams with no saved team', async () => {
    await page.route(read, noPresets)
    await page.goto('/teams')
    await expect(noTeams).toBeVisible()
    await expect(page.locator('main').getByRole('alert')).toHaveCount(0)
    await expect(page.locator('main').getByText('Loading teams…', { exact: true })).toHaveCount(0)
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })
})

// #1824 (#1579 part 7b): partial data and a large real-shaped dataset on the Overview, Work and the item page. The
// answers are the seeded ones, read once and edited, so every row has the real shape.
const CI_UNREADABLE = {
  code: 'required_ci_unreadable', label: 'Required CI cannot be read', since: '2026-12-01T09:00:00Z',
  reason: 'permission_missing', next_steps: [],
}
const LONG_WORDS = 'with a long title that a real issue can have when it names the screen, the read, the state and the fix in full, for every team that reads it on a phone or on a wide desktop'

type Body = Record<string, unknown>
type Row = { item: Body; owner: unknown; [key: string]: unknown }

/** `count` rows shaped like `template`, with their own ids and issue numbers and a long title. */
function rows(template: Row, from: number, count: number): Row[] {
  return Array.from({ length: count }, (_, index) => {
    const n = from + index
    const row = structuredClone(template)
    Object.assign(row.item, { id: 10_000 + n, issue_number: 5_000 + n, issue_title: `Large dataset row ${n} ${LONG_WORDS}` })
    return row
  })
}

test('@active partial data says what is not known, never zero', async ({ page }) => {
  const [overview, work, item] = SCREENS
  // The Overview: three items in an unknown state, and one team summary that did not read every item.
  const presets = await (await page.request.get('/api/v1/agent-teams/presets')).json() as { presets: { id: number }[] }
  const teamId = presets.presets[0].id
  const summaryRead = new RegExp(`/api/v1/agent-teams/presets/${teamId}/summary(\\?|$)`)
  const overviewRoutes: [RegExp, (route: Route) => Promise<void>][] = [
    [overview.read, await emptied(page, '/api/v1/factory/overview', body => { (body.counts as Record<string, number>).unknown = 3 })],
    [summaryRead, await emptied(page, `/api/v1/agent-teams/presets/${teamId}/summary`, body => {
      Object.assign(body, { coverage_complete: false, coverage_reason: [] })
    })],
  ]
  await atEachWidth(page, overview.name, async () => {
    for (const [pattern, handler] of overviewRoutes) await page.route(pattern, handler)
    await page.goto(overview.route)
    await expect(page.getByRole('link', { name: /^Unknown\s*3$/ })).toHaveAttribute('href', /category=unknown/)
    await expect(page.locator('main').getByText('This summary may be incomplete: Synth City did not read every item.').first()).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // Work: one row whose required CI cannot be read, and one row with no owner. Each check reads its own row, because
  // the seed already has other unassigned rows.
  let ciIssue = 0
  let unownedIssue = 0
  const partialWork = await emptied(page, '/api/v1/factory/work-items?category=open', body => {
    const [first, second] = body.items as Row[]
    first.item.required_ci_unreadable = CI_UNREADABLE
    second.owner = null
    ciIssue = first.item.issue_number as number
    unownedIssue = second.item.issue_number as number
  })
  const workRow = (issue: number) => work.data(page).locator('tbody tr').filter({ has: page.locator(`[title^="#${issue} "]`) })
  await atEachWidth(page, work.name, async () => {
    await page.route(work.read, partialWork)
    await page.goto(work.route)
    await expect(workRow(ciIssue)).toHaveCount(1)
    await expect(workRow(ciIssue).getByText('CI unreadable', { exact: true })).toHaveAttribute('title', 'Required CI cannot be read')
    await expect(workRow(unownedIssue)).toHaveCount(1)
    await expect(workRow(unownedIssue).getByText('Unassigned', { exact: true })).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // The item page: a state that was reported as unknown, and an owner whose harness is not known.
  const partialItem = await emptied(page, '/api/v1/factory/work-items/1', body => {
    const projection = body.work_item as Body
    projection.category = 'unknown'
    projection.owner = { configured_provider: null, member_id: null, name: 'Seeded builder', provider_label: null, slot_id: 1 }
  })
  await atEachWidth(page, item.name, async () => {
    await page.route(item.read, partialItem)
    await page.goto(item.route)
    const main = page.locator('main')
    await expect(main.getByText('Unknown state retained as reported; execution is not inferred.', { exact: true })).toBeVisible()
    // The owner closes the status line: "… · repository · team · owner (harness)".
    await expect(main.locator('p').filter({ hasText: /· Seeded builder \(harness unknown\)$/ }).first()).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })
})

test('@active a large dataset pages, truncates long titles and fits, on Work, the Overview and the item page', async ({ page }) => {
  const [overview, work, item] = SCREENS
  // Work: 50 of 5000 open items per page, with long titles, and a second page behind Load more.
  const open = await (await page.request.get('/api/v1/factory/work-items?category=open')).json() as Body
  const template = (open.items as Row[])[0]
  const firstPage = { ...open, items: rows(template, 0, 50), total: 5_000, has_more: true, next_cursor: 'e2e-page-2' }
  const secondPage = { ...open, items: rows(template, 50, 50), total: 5_000, has_more: true, next_cursor: 'e2e-page-3' }
  const pages = (route: Route) => route.fulfill({ json: route.request().url().includes('cursor=e2e-page-2') ? secondPage : firstPage })
  await atEachWidth(page, work.name, async () => {
    await page.route(work.read, pages)
    await page.goto(work.route)
    const main = page.locator('main')
    await expect(main.getByText(/^50 loaded \/ 5000 matching/)).toBeVisible()
    const title = work.data(page).locator('[title^="#5000 Large dataset row 0 "]')
    await expect(title).toHaveAttribute('title', `#5000 Large dataset row 0 ${LONG_WORDS} · ${(template.repository as Body).display_name}`)
    expect(await title.evaluate(element => element.scrollWidth > element.clientWidth), 'a long title is cut, not wrapped').toBe(true)
    await expectNoSidewaysScroll(page)
    await main.getByRole('button', { name: 'Load more', exact: true }).click()
    await expect(main.getByText(/^100 loaded \/ 5000 matching/)).toBeVisible()
    await expect(work.data(page).locator('[title^="#5099 Large dataset row 99 "]')).toHaveCount(1)
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // The Overview: of many active and review items it shows the latest 8 and a link to all work.
  const active = { ...open, items: rows(template, 100, 8), total: 40, has_more: true, next_cursor: 'e2e-active-2' }
  const review = { ...open, items: rows(template, 200, 8), total: 40, has_more: true, next_cursor: 'e2e-review-2' }
  const activeWork = (route: Route) => route.fulfill({ json: route.request().url().includes('category=review') ? review : active })
  await atEachWidth(page, overview.name, async () => {
    await page.route(/\/api\/v1\/factory\/work-items\?(.*&)?category=(active|review)&limit=8/, activeWork)
    await page.goto(overview.route)
    const section = page.locator('section[aria-labelledby="active-work-heading"]')
    await expect(section.getByRole('heading', { name: /^Active work\s*8$/ })).toBeVisible()
    await expect(section.locator('tbody tr')).toHaveCount(8)
    await expect(section.getByRole('link', { name: 'All work ›', exact: true })).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // The item page: a long title is shown in full. Its text is in the DOM and nothing inside the heading clips it, so
  // every boxed element of the heading fits its own width and height, and the heading stays inside the viewport.
  const longTitle = `Large dataset item ${LONG_WORDS}`
  const longItem = await emptied(page, '/api/v1/factory/work-items/1', body => {
    ((body.work_item as Body).item as Body).issue_title = longTitle
  })
  await atEachWidth(page, item.name, async () => {
    await page.route(item.read, longItem)
    await page.goto(item.route)
    const heading = page.getByRole('heading', { name: /#101/ }).first()
    await expect(heading).toBeVisible()
    await expect(heading).toContainText(longTitle)
    const clipped = await heading.evaluate(root => [root, ...root.querySelectorAll('*')]
      .filter(element => element.clientWidth > 0)
      .filter(element => element.scrollWidth > element.clientWidth + 1 || element.scrollHeight > element.clientHeight + 1)
      .map(element => element.tagName.toLowerCase()))
    expect(clipped, 'heading elements whose text does not fit their box').toEqual([])
    const box = await heading.boundingBox()
    expect(box, 'the heading has a box').not.toBeNull()
    expect(box!.x, 'the heading starts inside the viewport').toBeGreaterThanOrEqual(0)
    expect(box!.x + box!.width, 'the heading ends inside the viewport').toBeLessThanOrEqual(page.viewportSize()!.width)
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })
})

// #1827 (#1579 part 8b): partial data and a large real-shaped dataset on the Teams roster and team page, Repositories
// and the campaign retrospective. The Teams and Repositories answers are the seeded ones, read once and edited; the
// campaign is the v4.4 campaign's snapshot, because the seed has no campaign.
type Preset = { id: number; name: string; leader_slot_id: number | null; slots: Body[]; [key: string]: unknown }
type Repository = { scope_id: number; github: Body; team: Body; poll: Body; [key: string]: unknown }

/** The member row of a team page, by the member's name. */
function memberRow(page: Page, name: string) {
  return page.locator('li').filter({ has: page.getByRole('button', { name: `Details for ${name}`, exact: true }) })
}

/**
 * Open a team page on its Members tab. A team with repository scopes switches to Autonomy once its scopes answer, so
 * wait for that answer first, then check that Members is the selected tab.
 */
async function openMembers(page: Page, teamId: number): Promise<void> {
  const scopes = page.waitForResponse(response => response.url().includes(`/api/v1/agent-teams/presets/${teamId}/github-scopes`))
  await page.goto(`/teams/${teamId}`)
  await scopes
  const members = page.getByRole('tab', { name: 'Members', exact: true })
  await members.click()
  await expect(members).toHaveAttribute('aria-selected', 'true')
}

/** The Repositories row of a repository, by its owner/name. */
function repositoryRow(page: Page, fullName: string) {
  return page.getByRole('table', { name: 'Repositories that Synth City watches' }).locator('tbody tr')
    .filter({ has: page.locator(`[title="${fullName}"]`) })
}

test('@active partial data on Teams, Repositories and the campaign says what is not known, never zero', async ({ page }) => {
  // Teams: a team with no Leader set, and a member with no role.
  const presets = await (await page.request.get('/api/v1/agent-teams/presets')).json() as { presets: Preset[] }
  const team = structuredClone(presets.presets[0])
  team.leader_slot_id = null
  const member = team.slots[0]
  member.role = ''
  const partialPresets = (route: Route) => route.fulfill({ json: { ...presets, presets: [team, ...presets.presets.slice(1)] } })
  await atEachWidth(page, 'Team page', async () => {
    await page.route(/\/api\/v1\/agent-teams\/presets$/, partialPresets)
    await openMembers(page, team.id)
    await expect(page.locator('main dl').getByText('none set', { exact: true })).toBeVisible()
    await expect(memberRow(page, member.display_name as string).getByText('Unassigned', { exact: true })).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // Repositories: a repository that was never polled says Unknown in its own row.
  let neverPolled = ''
  const partialRepositories = await emptied(page, '/api/v1/factory/repositories', body => {
    const [first] = body.repositories as Repository[]
    first.poll = { ...first.poll, last_polled_at: null }
    neverPolled = `${first.github.owner}/${first.github.name}`
  })
  const [, , , repositories, campaign] = SCREENS
  await atEachWidth(page, repositories.name, async () => {
    await page.route(repositories.read, partialRepositories)
    await page.goto(repositories.route)
    await expect(repositoryRow(page, neverPolled)).toHaveCount(1)
    await expect(repositoryRow(page, neverPolled).getByText('Unknown', { exact: true })).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // The campaign: a snapshot that records no coverage and has no ranking says so.
  const partialSnapshot = { ...campaignPage, snapshot: { ...campaignPage.snapshot, recorded_coverage: [], bottlenecks: null } }
  await atEachWidth(page, campaign.name, async () => {
    await page.route(campaign.read, route => route.fulfill({ json: partialSnapshot }))
    await page.route(NO_ASKS, route => route.fulfill({ json: [] }))
    await page.goto(campaign.route)
    const main = page.locator('main')
    await expect(main.getByText('Coverage: unknown — the snapshot records no coverage').first()).toBeVisible()
    // The ranking is on the Analysis tab, whose link reads "Analysis" or "Analysis needs a look".
    await main.getByRole('link', { name: /^Analysis/ }).click()
    await expect(main.getByRole('region', { name: 'Top bottlenecks' }).getByText(/the snapshot has no ranking/).first()).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })
})

test('@active a large dataset pages, truncates long names and fits on Teams, Repositories and the campaign', async ({ page }) => {
  const NAME_WORDS = 'a long name that a real team or repository can have when it names its product, area and owner in full'
  // Teams: 30 teams with long names in the roster, and a team with 20 members.
  const presets = await (await page.request.get('/api/v1/agent-teams/presets')).json() as { presets: Preset[] }
  const team = structuredClone(presets.presets[0])
  const slotTemplate = team.slots[0]
  team.slots = Array.from({ length: 20 }, (_, index) => ({ ...structuredClone(slotTemplate), id: 90_000 + index, display_name: `Member ${index} with ${NAME_WORDS}` }))
  team.leader_slot_id = null
  const others = Array.from({ length: 29 }, (_, index) => ({ ...structuredClone(presets.presets[0]), id: 80_000 + index, name: `Team ${index} ${NAME_WORDS}` }))
  const largePresets = (route: Route) => route.fulfill({ json: { ...presets, presets: [team, ...others] } })
  await atEachWidth(page, 'Teams', async () => {
    await page.route(/\/api\/v1\/agent-teams\/presets$/, largePresets)
    await openMembers(page, team.id)
    await expect(page.getByRole('navigation', { name: 'Saved teams' }).getByRole('button')).toHaveCount(30)
    await expect(page.getByRole('button', { name: /^Details for Member \d+ with / })).toHaveCount(20)
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // Repositories: 50 of 500 watched repositories with long names, and the next page behind Load more.
  const listed = await (await page.request.get('/api/v1/factory/repositories')).json() as Body
  const template = (listed.repositories as Repository[])[0]
  const repositoryRows = (from: number) => Array.from({ length: 50 }, (_, index) => {
    const row = structuredClone(template)
    row.scope_id = 70_000 + from + index
    row.github = { ...row.github, name: `large-dataset-repository-${from + index}-${NAME_WORDS.replace(/\W+/g, '-')}` }
    return row
  })
  const firstPage = { ...listed, repositories: repositoryRows(0), total: 500, has_more: true, next_cursor: 'e2e-repositories-2' }
  const secondPage = { ...listed, repositories: repositoryRows(50), total: 500, has_more: true, next_cursor: 'e2e-repositories-3' }
  const [, , , repositories, campaign] = SCREENS
  const firstName = `${template.github.owner}/large-dataset-repository-0-${NAME_WORDS.replace(/\W+/g, '-')}`
  await atEachWidth(page, repositories.name, async () => {
    await page.route(repositories.read, route => route.fulfill({ json: firstPage }))
    await page.route(/\/api\/v1\/factory\/repositories\?cursor=e2e-repositories-2/, route => route.fulfill({ json: secondPage }))
    await page.goto(repositories.route)
    const main = page.locator('main')
    await expect(main.getByText(/^50 loaded \/ 500 matching/)).toBeVisible()
    const name = repositories.data(page).locator(`[title="${firstName}"]`)
    await expect(name).toHaveCount(1)
    expect(await name.evaluate(element => element.scrollWidth > element.clientWidth), 'a long name is cut, not wrapped').toBe(true)
    await expectNoSidewaysScroll(page)
    await main.getByRole('button', { name: 'Load more', exact: true }).click()
    await expect(main.getByText(/^100 loaded \/ 500 matching/)).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })

  // The campaign: the v4.4 campaign's snapshot shows its top three bottlenecks and the others above the thresholds.
  await atEachWidth(page, campaign.name, async () => {
    await page.route(campaign.read, route => route.fulfill({ json: campaignPage }))
    await page.route(NO_ASKS, route => route.fulfill({ json: [] }))
    await page.goto(campaign.route)
    await expect(campaign.data(page)).toBeVisible()
    await page.locator('main').getByRole('link', { name: /^Analysis/ }).click()
    const top = page.getByRole('region', { name: 'Top bottlenecks' })
    await expect(top.getByRole('article')).toHaveCount(3)
    await expect(top.getByText(/^Also above the thresholds/).first()).toBeVisible()
    await expectNoSidewaysScroll(page)
    await page.unrouteAll({ behavior: 'wait' })
  })
})
