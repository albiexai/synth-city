import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'

// #542: a team opens as a readable page. At 1440 × 900 the header and all
// members of a 4-member team are visible without scrolling; no editable field
// shows until the person selects Edit team; no charter text shows until a
// member row is expanded.
// Seed (scripts/e2e/scenarios.py, seed_lane_b): "Docs crew" (team 5) has 4
// members and no scope. Each seeded slot has "Synthetic charter for <name>."
// Design reference: screen 06 (Teams).
// Active since #542.

const TEAM = '/teams/5'
const MEMBERS = ['D2 Docs lead', 'D3 Writer', 'D4 Editor', 'D5 Reviewer']

test.use({ viewport: { width: 1440, height: 900 } })

for (const width of [1440, 390]) {
  for (const theme of ['light', 'dark'] as const) {
    test(`@active the Directors link opens actual assignments at ${width}px in ${theme}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await useTheme(page, theme)
      const directory = [
        { id: 1, github_login: null, display_name: 'Director', is_bootstrap: true },
        { id: 2, github_login: 'fixture-member', display_name: 'Fixture Member', is_bootstrap: false },
        { id: 3, github_login: 'another-member', display_name: 'Another Member', is_bootstrap: false },
      ]
      const addedAt = '2026-12-01T10:00:00Z'
      await page.route('**/api/v1/users', (route) => route.fulfill({ json: directory }))
      await page.route('**/api/v1/agent-teams/presets/5/directors', (route) => route.fulfill({ json: {
        created_by_user_id: 47,
        directors: [
          { user_id: 1, display_name: 'Director', added_at: addedAt, added_by_user_id: null },
          { user_id: 2, display_name: 'Fixture Member', added_at: addedAt, added_by_user_id: 47 },
        ],
      } }))

      await page.goto(`${TEAM}#directors`)
      const panel = page.getByRole('region', { name: 'Directors' })
      await expect(panel).toHaveAttribute('id', 'directors')
      await expect(panel.getByText('fixture-member', { exact: true })).toBeVisible()
      await expect(panel.getByText('Added at upgrade to 4.5')).toBeVisible()
      await expect(panel.getByText(/Added by removed user/)).toBeVisible()
      await expect(page.getByLabel('Team: Docs crew').getByText('removed user', { exact: false })).toBeAttached()
      await expect(page.getByRole('link', { name: 'View Directors' })).toHaveAttribute('href', `${TEAM}#directors`)
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)

      await panel.getByRole('combobox', { name: 'Add a Director' }).selectOption('3')
      await panel.getByRole('button', { name: 'Add', exact: true }).click()
      const prompt = page.getByRole('dialog', { name: 'Director key' })
      await expect(prompt.getByLabel('Director key')).toBeVisible()
      await prompt.getByRole('button', { name: 'Cancel' }).click()
    })
  }
}

// #2255: an admin who does not direct the team reads why the controls are off, and finds the add-yourself link, before
// the controls on a phone. With room, the controls stay beside the title and the notice sits under it.
for (const width of [1440, 390]) {
  for (const theme of ['light', 'dark'] as const) {
    test(`@active the admin self-add notice comes before the team actions at ${width}px in ${theme}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await useTheme(page, theme)
      await page.addInitScript(() => sessionStorage.setItem('synthCityUserSession', 'synthetic-admin-session'))
      await page.route('**/api/v1/auth/status', (route) => route.fulfill({ json: { signin_enabled: true, device_flow_enabled: false } }))
      await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
        user_id: 25, github_login: 'fixture-admin', display_name: 'Fixture Admin', role: 'admin',
        is_bootstrap: false, credential: 'session', directed_preset_ids: [],
      } }))
      await page.goto(TEAM)
      const header = page.getByLabel('Team: Docs crew')
      const link = header.getByRole('link', { name: 'Add yourself as a Director' })
      await expect(link).toBeVisible()
      const plan = header.getByRole('button', { name: 'Plan launch' })
      const noticeId = await plan.getAttribute('aria-describedby')
      expect(noticeId).toBeTruthy()
      const notice = header.locator(`[id="${noticeId}"]`)
      await expect(notice).toBeVisible()
      for (const name of [/autonomy/, 'Plan launch', 'Edit team']) {
        const control = header.getByRole('button', { name })
        await expect(control).toBeVisible()
        await expect(control).toHaveAttribute('aria-disabled', 'true')
        await expect(control).toHaveAttribute('aria-describedby', noticeId!)
      }
      const box = async (locator: typeof link) => (await locator.boundingBox())!
      const title = await box(header.getByRole('heading', { name: 'Docs crew' }))
      const noticeBox = await box(notice)
      const linkBox = await box(link)
      const firstAction = await box(header.getByRole('button', { name: /autonomy/ }))
      if (width <= 400) {
        expect(noticeBox.y + noticeBox.height).toBeLessThanOrEqual(firstAction.y + 1)
        expect(linkBox.y + linkBox.height).toBeLessThanOrEqual(firstAction.y + 1)
        expect(noticeBox.y).toBeGreaterThanOrEqual(title.y + title.height - 1)
      } else {
        expect(firstAction.x).toBeGreaterThan(title.x + title.width - 1)
        expect(firstAction.y).toBeLessThan(noticeBox.y + noticeBox.height)
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
      expect(await contrastFailures(header)).toEqual([])
    })
  }
}

for (const width of [1440, 390]) {
  for (const shared of [true, false]) {
    test(`@active the shared-user warning follows the install at ${width}px (shared: ${shared})`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await page.route('**/api/v1/providers', async route => {
        const response = await route.fetch()
        const registry = await response.json()
        await route.fulfill({ response, json: { ...registry, installation_search: {
          controller_user: 'controller', agent_user: shared ? null : 'agent', path: '',
        } } })
      })
      await page.route('**/api/v1/agent-mail/authentication-status', route => route.fulfill({
        json: { director_key_configured: true },
      }))
      const scopeLoaded = page.waitForResponse('**/api/v1/providers')
      await page.goto(TEAM)
      await scopeLoaded
      const warning = /agents running as the controller can read the Director key/i
      if (shared) await expect(page.locator('main').getByText(warning)).toBeVisible()
      else await expect(page.locator('main').getByText(warning)).toHaveCount(0)
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)

      await page.getByRole('button', { name: 'From Mail' }).click()
      const prompt = page.getByRole('dialog', { name: 'Director key' })
      await expect(prompt).toBeVisible()
      if (shared) await expect(prompt.getByText(warning)).toBeVisible()
      else await expect(prompt.getByText(warning)).toHaveCount(0)
      expect((await prompt.boundingBox())?.width).toBeLessThanOrEqual(width)

      await page.goto('/agent-bridge')
      await page.getByRole('button', { name: 'More actions for B1 Backend' }).click()
      await page.getByRole('menuitem', { name: /Kill session/ }).click()
      const killPrompt = page.getByRole('dialog', { name: /^Kill / })
      await expect(killPrompt.getByLabel('Director key')).toBeVisible()
      if (shared) await expect(killPrompt.getByText(warning)).toBeVisible()
      else await expect(killPrompt.getByText(warning)).toHaveCount(0)
      await killPrompt.getByRole('button', { name: 'Cancel' }).click()
    })
  }

  test(`@active shows a queued handoff on the team and its work item at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const now = Date.now()
    let queued = true
    await page.route(/\/agent-teams\/presets\/1\/github-work-items\?/, async (route) => {
      const response = await route.fetch()
      const body = await response.json()
      const item = body.items.find((entry: { id: number }) => entry.id === 3)
      if (queued) Object.assign(item, {
        handoff_state: 'queued',
        handoff_target_slot_id: 4,
        handoff_queued_at: new Date(now - 10 * 60_000).toISOString(),
        handoff_expires_at: new Date(now + 20 * 60_000).toISOString(),
      })
      await route.fulfill({ response, json: body })
    })
    await page.goto('/teams/1?tab=autonomy')
    const queue = page.getByRole('region', { name: 'Queued handoffs' })
    await expect(queue.getByText('F1 Frontend', { exact: true })).toBeVisible()
    await expect(queue.getByText(/\d+ min ago/)).toBeVisible()
    await expect(queue.getByText('Expires', { exact: true })).toBeVisible()
    await queue.getByRole('link', { name: '#103' }).click()

    const handoff = page.getByRole('region', { name: 'Queued handoff', exact: true })
    await expect(handoff.getByText('F1 Frontend', { exact: true })).toBeVisible()
    await expect(handoff.getByText(/\d+ min ago/)).toBeVisible()
    await expect(handoff.getByText('Expires', { exact: true })).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)

    queued = false
    const headerWork = '**/api/v1/factory/work-items?team_id=1&limit=1'
    let releaseHeader!: () => void
    const headerHeld = new Promise<void>(resolve => { releaseHeader = resolve })
    await page.route(headerWork, async route => {
      const response = await route.fetch()
      await headerHeld
      await route.fulfill({ response })
    }, { times: 1 })

    const linkOptions = { name: 'View in Work ›', exact: true }
    const viewInWork = page.getByRole('tabpanel', { name: 'Autonomy' }).getByRole('link', linkOptions)
    try {
      await Promise.all([page.waitForRequest(headerWork), page.goto('/teams/1?tab=autonomy')])
      await expect(viewInWork).toBeVisible()
      await expect(page.getByRole('link', linkOptions)).toHaveCount(1)
    } finally {
      releaseHeader()
    }
    await expect(page.getByRole('link', linkOptions)).toHaveCount(2)
    await expect(viewInWork).toBeVisible()
    await expect(queue).toHaveCount(0)
  })
}

test('@active the header and all 4 members are visible without scrolling', async ({ page }) => {
  await page.goto(TEAM)
  await expect(page.locator('main').getByRole('heading', { name: 'Docs crew' }).first()).toBeInViewport()
  for (const member of MEMBERS) {
    await expect(page.locator('main').getByText(member, { exact: true }).first(), member).toBeInViewport()
  }
  expect(await page.evaluate(() => window.scrollY)).toBe(0)
})

// #1413 (review 388): the member queue lines are part of the page. The names journey above needs one pixel of each name
// in view, so it could not see a queue line that fell below the pane once the queue data had arrived.
test('@active the queue lines of all 4 members are visible without scrolling once the data has settled', async ({ page }) => {
  await page.goto(TEAM)
  const queues = page.locator('main').getByRole('group', { name: /^Queue of / })
  await expect(queues).toHaveCount(MEMBERS.length)
  // The read has answered when each line shows its settled text instead of "Reading the queue…".
  for (let index = 0; index < MEMBERS.length; index += 1) {
    await expect(queues.nth(index)).toHaveText(/Nothing queued/)
  }
  expect(await page.evaluate(() => window.scrollY)).toBe(0)
  for (let index = 0; index < MEMBERS.length; index += 1) {
    // ratio 1: the whole line is inside the viewport and inside every scrolling pane around it.
    await expect(queues.nth(index), `queue line ${index + 1}`).toBeInViewport({ ratio: 1 })
  }
})

// #1413 (review 389): a busy queue line (a running item with a long title and four queued items) has to wrap inside the
// member card on a phone. The journeys above use idle members, whose line is one short phrase.
for (const theme of ['light', 'dark'] as const) {
  test(`@active a busy member queue stays inside its card at 390px in ${theme}`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 })
    await useTheme(page, theme)
    const presets = await (await page.request.get('/api/v1/agent-teams/presets')).json() as { presets: { id: number; slots: { id: number; display_name: string }[] }[] }
    const member = presets.presets.find(preset => preset.id === 5)!.slots[0]
    const row = (id: number, issue: number, title: string, category: 'active' | 'queued', position?: number) => ({
      category,
      item: { id, issue_number: issue, issue_title: title, dispatch_status: category === 'active' ? 'verifying' : 'pending' },
      owner: { slot_id: member.id },
      repository: { scope_id: 1 },
      owner_queue_position: position,
    })
    const longTitle = 'Show the plan-size limit in Work and keep the title long enough to wrap on a phone screen twice over'
    await page.route(/\/api\/v1\/factory\/work-items\?.*category=open/, route => route.fulfill({
      json: {
        items: [
          row(9001, 2001, longTitle, 'active'),
          ...[1, 2, 3, 4].map(position => row(9100 + position, 2100 + position, `Queued ${position}`, 'queued', position)),
        ],
        total: 5, has_more: false, next_cursor: null,
      },
    }))
    await page.goto(TEAM)
    const queue = page.locator('main').getByRole('group', { name: `Queue of ${member.display_name}` })
    // Settled: the busy line shows its running item, not "Reading the queue…".
    await expect(queue.getByRole('link', { name: '#2001' })).toBeVisible()
    await expect(queue.getByRole('link', { name: 'and 1 more ›' })).toBeVisible()
    const card = queue.locator('xpath=ancestor::li[1]')
    const [queueBox, cardBox] = [await queue.boundingBox(), await card.boundingBox()]
    expect(queueBox && cardBox, 'both boxes exist').toBeTruthy()
    expect(queueBox!.x + queueBox!.width, 'the queue line ends inside its member card').toBeLessThanOrEqual(cardBox!.x + cardBox!.width + 0.5)
    const overflow = await page.evaluate(() => {
      const main = document.querySelector('main')!
      return { page: document.documentElement.scrollWidth - document.documentElement.clientWidth, main: main.scrollWidth - main.clientWidth }
    })
    expect(overflow.page, 'horizontal page overflow in px').toBeLessThanOrEqual(0)
    expect(overflow.main, 'horizontal overflow inside main in px').toBeLessThanOrEqual(0)
    // The card sits below the fold on a phone, so reach the link by scrolling, then it must be wholly in view.
    const first = queue.getByRole('link').first()
    await first.scrollIntoViewIfNeeded()
    await expect(first).toBeInViewport({ ratio: 1 })
  })
}

test('@active no editable field shows until Edit team', async ({ page }) => {
  await page.goto(TEAM)
  const main = page.locator('main')
  await expect(main.getByText('D2 Docs lead').first()).toBeVisible()
  await expect(main.locator('input:not([type=checkbox]), textarea, select')).toHaveCount(0)
  await main.getByRole('button', { name: 'Edit team' }).click()
  await expect(main.locator('input:not([type=checkbox]), textarea').first()).toBeVisible()
})

test('@active no charter shows until a member row is expanded', async ({ page }) => {
  await page.goto(TEAM)
  const main = page.locator('main')
  await expect(main.getByText('D3 Writer').first()).toBeVisible()
  await expect(main.getByText(/Synthetic charter for/)).toHaveCount(0)
  const row = main.getByText('D3 Writer', { exact: true }).first()
    .locator('xpath=ancestor::*[self::li or self::article or self::details or contains(@class,"border")][1]')
  await row.getByRole('button', { name: /expand|details|show|more/i }).first().click()
  await expect(row.getByText('Synthetic charter for D3 Writer.')).toBeVisible()
})

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the team page meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await page.goto(TEAM)
    await expect(page.locator('main').getByText('D2 Docs lead').first()).toBeVisible()
    const failures = await contrastFailures(page.locator('main'))
    expect(failures, JSON.stringify(failures)).toEqual([])
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}
