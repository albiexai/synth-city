import type { Page, Route } from '@playwright/test'
import { expect, test } from '../support/guard'
import { AS_ADMIN } from '../support/person'

// #1800 (#1647 part 6): the three states of the Overview, one after the other, at desktop and phone width. The page answers three
// questions: is anything waiting for me, is anything broken, what is each team doing. Each test serves the page the real answers of
// the seed with the one change that makes its state (nothing is invented):
//   all clear: the scheduler runs, no team reports an action, no operations finding is open;
//   needs you: the scheduler runs, the teams report their Director actions (the seed has some);
//   problems:  the scheduler is stopped and an operations finding is open.
// Existing specs cover the layout, the loading and error states, and the filters. None walks these states.

type Json = Record<string, unknown>
const VIEWPORTS = [{ name: 'desktop', width: 1440, height: 900 }, { name: 'phone', width: 390, height: 844 }] as const

async function read(page: Page, path: string): Promise<Json> {
  const response = await page.request.get(path, AS_ADMIN)
  expect(response.ok(), `GET ${path}`).toBe(true)
  return await response.json() as Json
}

/** Answer with a body read up front, so no handler waits on a fetch when the page cancels a read. */
const answer = (body: Json) => async (route: Route) => {
  try {
    await route.fulfill({ json: body })
  } catch (error) {
    if (!/Route is already handled/.test(String(error))) throw error
  }
}

const FINDING = {
  id: 1, kind: 'poll_rolled_back', subject: 'repo:example-org/sample-app', status: 'open', occurrences: 2,
  detail: 'A poll of example-org/sample-app failed and its uncommitted writes were discarded.',
  first_seen_at: new Date(Date.now() - 3_600_000).toISOString(), last_seen_at: new Date().toISOString(),
}

/** Route the Overview reads for one state. `clear` empties what the teams report; `findings` sets the open operations findings. */
async function serve(page: Page, state: { running: boolean; clear: boolean; findings: boolean }): Promise<void> {
  const overview = await read(page, '/api/v1/factory/overview')
  const automation = overview.automation as Json
  const runtime = automation.runtime as Json
  runtime.mode = 'normal'
  runtime.scheduler_state = state.running ? 'running' : 'stopped'
  // A paused repository is not blocked intake, so the status line reads the scheduler and nothing else.
  automation.intake_blocked_scopes = automation.paused_scopes
  await page.route(/\/api\/v1\/factory\/overview(\?|$)/, answer(overview))
  await page.route(/\/api\/v1\/health\/findings$/, answer(
    state.findings
      ? { health: 'degraded', reasons: ['poll_rolled_back'], open_findings: 1, findings: [FINDING] }
      : { health: 'ok', reasons: [], open_findings: 0, findings: [] }))
  const presets = (await read(page, '/api/v1/agent-teams/presets')).presets as { id: number }[]
  for (const { id } of presets) {
    const summary = await read(page, `/api/v1/agent-teams/presets/${id}/summary`)
    if (state.clear) {
      Object.assign(summary, { human_actions: [], attention: [], waiting_input: [], reminder_attention: [], required_ci_unreadable: [],
        dependency_problems: [], dependency_problem_count: 0 })
      const supervisor = summary.supervisor_observation as Json | null
      if (supervisor) supervisor.attention = null
    }
    await page.route(new RegExp(`/api/v1/agent-teams/presets/${id}/summary(\\?|$)`), answer(summary))
  }
}

/** Nothing scrolls sideways: neither the page nor main#main-content. */
async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => {
    const main = document.getElementById('main-content')
    return { page: document.documentElement.scrollWidth - window.innerWidth, main: main ? main.scrollWidth - main.clientWidth : Number.NaN }
  })
  expect(overflow.page, 'horizontal page overflow in px').toBeLessThanOrEqual(0)
  expect(overflow.main, 'horizontal overflow inside main#main-content in px').toBeLessThanOrEqual(0)
}

/** The status line is the first section under the title, above every section that answers a question. */
async function expectStatusLineFirst(status: ReturnType<Page['locator']>, below: ReturnType<Page['locator']>): Promise<void> {
  const [a, b] = [await status.boundingBox(), await below.boundingBox()]
  expect(a && b && a.y < b.y, 'the status line sits above the section it introduces').toBe(true)
}

async function atEachWidth(page: Page, state: string, exercise: (width: number) => Promise<void>): Promise<void> {
  for (const { name, width, height } of VIEWPORTS) {
    await test.step(`${state}, ${name} (${width}px)`, async () => {
      await page.setViewportSize({ width, height })
      await page.goto('/')
      await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible()
      await exercise(width)
      await expectNoSidewaysScroll(page)
    })
  }
}

test('@active all clear: the factory runs, nothing needs the Director and no operations finding is open', async ({ page }) => {
  await serve(page, { running: true, clear: true, findings: false })
  const main = page.locator('main')
  await atEachWidth(page, 'All clear', async (width) => {
    const status = main.getByText('Factory running.', { exact: true })
    const clear = main.getByText('Nothing needs you right now.', { exact: true })
    await expect(status).toBeVisible()
    await expect(clear).toBeVisible()
    await expect(page.getByRole('heading', { name: /^Needs you/ })).toHaveCount(0)
    await expect(page.getByRole('heading', { name: /Needs a look: operations/ })).toHaveCount(0)
    await expect(main).not.toContainText(/scheduler is stopped/i)
    await expect(page.getByRole('heading', { name: 'Teams at a glance' })).toBeVisible()
    await expect(page.getByRole('link', { name: /^Needs attention/ })).toBeVisible()
    await expectStatusLineFirst(status, page.getByRole('heading', { name: 'Teams at a glance' }))
    if (width === 1440) await expect(clear).toBeInViewport()
  })
})

test('@active needs you: the factory runs and the teams report Director actions, each with a link to its item', async ({ page }) => {
  await serve(page, { running: true, clear: false, findings: false })
  const main = page.locator('main')
  await atEachWidth(page, 'Needs you', async (width) => {
    const heading = page.getByRole('heading', { name: /^Needs you/ })
    await expect(main.getByText('Factory running.', { exact: true })).toBeVisible()
    await expect(heading).toBeVisible()
    await expect(heading).toContainText(/\d/)
    await expect(main.getByRole('link', { name: /^Open #\d+/ }).first()).toBeVisible()
    await expect(main.getByText('Nothing needs you right now.')).toHaveCount(0)
    await expect(page.getByRole('heading', { name: /Needs a look: operations/ })).toHaveCount(0)
    await expectStatusLineFirst(main.getByText('Factory running.', { exact: true }), heading)
    if (width === 1440) await expect(heading).toBeInViewport()
  })
})

test('@active problems: a stopped scheduler shows in the status line, an operations finding shows, and the details open by keyboard', async ({ page }) => {
  await serve(page, { running: false, clear: false, findings: true })
  const main = page.locator('main')
  await atEachWidth(page, 'Problems', async () => {
    const status = main.getByText('The scheduler is stopped.', { exact: true })
    await expect(status).toBeVisible()
    await expect(main.getByText('Synth City blocks normal intake.')).toBeVisible()
    await expect(main.getByText('Factory running.')).toHaveCount(0)
    const finding = page.getByRole('heading', { name: /Needs a look: operations/ })
    await expect(finding).toBeVisible()
    await expect(main.getByText('poll_rolled_back')).toBeVisible()
    await expectStatusLineFirst(status, finding)
    // Without opening any details the stopped scheduler is already said. The button opens them by keyboard and moves focus there.
    const button = page.getByRole('button', { name: 'Automation details' })
    await expect(button).toHaveAttribute('aria-expanded', 'false')
    await button.focus()
    await page.keyboard.press('Enter')
    await expect(button).toHaveAttribute('aria-expanded', 'true')
    await expect(main.getByText('Scheduler stopped: normal intake is blocked.')).toBeVisible()
    await expect(page.locator('#automation-details > summary')).toBeFocused()
  })
})

// #2683: the longest count text, with names that cannot break, on the team row and on the team page's card.
test('@active the exact count and its notes fit on the row and the card', async ({ page }) => {
  const missing = `milestone '${'release-with-a-long-name-'.repeat(3)}v4.7'`
  const unread = `example-org/${'a-repository-with-a-long-name-'.repeat(2)}end`
  const presets = (await read(page, '/api/v1/agent-teams/presets')).presets as { id: number }[]
  const id = presets[0].id
  const summary = await read(page, `/api/v1/agent-teams/presets/${id}/summary`)
  const observed = '2026-01-02T12:00:00Z'
  summary.campaign = {
    ...(summary.campaign as Json), campaign_status: 'active', backlog_state: 'backlog unavailable',
    in_scope_count: null, not_started_count: null, backlog_note: 'not_found', backlog_observed_at: observed,
    counts: { done: 12, under_way: 2, attention: 1, held_or_queued: 3, not_started: 22, total: 40 },
    uncertain_closed_count: 3,
    backlog_repositories: [
      { scope_id: 1, repository: 'example-org/sample-app', state: 'not_found', missing, observed_at: observed },
      { scope_id: 2, repository: unread, state: 'unread', observed_at: null },
    ],
  }
  await page.route(new RegExp(`/api/v1/agent-teams/presets/${id}/summary(\\?|$)`), answer(summary))
  const words = new RegExp(
    `12 of 40 done, as of .*Jan.*, without ${unread} · ${missing} no longer exists · 3 closed issues could not be matched`)
  await atEachWidth(page, 'Exact count row', async () => {
    await expect(page.locator('main').getByText(words)).toBeVisible()
  })
  await page.goto(`/teams/${id}`)
  await page.getByRole('tab', { name: 'Members' }).click()
  const card = page.getByRole('article', { name: /^Progress:/ })
  await expect(card.getByText(words)).toBeVisible()
  await expect(card.getByRole('img')).toBeVisible()
  await expectNoSidewaysScroll(page)
})
