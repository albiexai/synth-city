import type { Locator } from '@playwright/test'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'

// #544 (merged, PR #660): a team URL that names no team shows no team and no
// editable form; no slot shows a charter under the routing label. PR #660 also
// gives the backlog assessment age a short form.
// Seed (scripts/e2e/scenarios.py, seed_lane_b): B1 Backend has the routing
// label "backend"; F1 Frontend has no label and an expertise text.
// Design reference: screen 06 (Teams).
// @active since #544 merged into release/v3.1 (PR #660).

/** The title, both Close controls and Launch are completely inside the window. */
async function expectControlsInView(dialog: Locator) {
  await expect(dialog.getByRole('heading', { name: 'Launch Plan' })).toBeInViewport({ ratio: 1 })
  await expect(dialog.getByRole('button', { name: 'Close' })).toHaveCount(2)
  for (const close of await dialog.getByRole('button', { name: 'Close' }).all()) await expect(close).toBeInViewport({ ratio: 1 })
  await expect(dialog.getByRole('button', { name: 'Launch', exact: true })).toBeInViewport({ ratio: 1 })
}

for (const id of ['abc', '999', '0']) {
  test(`@active /teams/${id} shows no team and no editable form`, async ({ page }) => {
    const perTeam: string[] = []
    page.on('request', request => {
      if (new RegExp(`/api/v1/agent-teams/presets/${id}(/|$)`).test(request.url())) perTeam.push(request.url())
    })
    await page.goto(`/teams/${id}`)
    const main = page.locator('main')
    await expect(main.getByText('This team does not exist. Select a team from the list.')).toBeVisible()
    await expect(main.getByRole('button', { name: /^Release crew/ })).toBeVisible()
    await expect(main.locator('input, textarea')).toHaveCount(0)
    await expect(main.getByRole('button', { name: 'Save', exact: true })).toHaveCount(0)
    await page.waitForLoadState('networkidle').catch(() => undefined)
    expect(perTeam, 'no per-team request for an unknown team').toEqual([])
  })
}

test('@active the routing block shows labels, and expertise has its own label', async ({ page }) => {
  await page.goto('/teams/1?tab=roster')
  const main = page.locator('main')
  await expect(main.getByText('B1 Backend').first()).toBeVisible()
  const text = (await main.innerText()).replace(/\s+/g, ' ')
  expect(text).toMatch(/B1 Backend .*?GitHub dispatch routing backend/i)
  expect(text).toMatch(/F1 Frontend .*?GitHub dispatch routing None Expertise Frontend pages and accessibility\./i)
  expect(text, 'no charter under the routing label').not.toContain('Synthetic charter')
})

test('@active the backlog assessment age uses the short form', async ({ page }) => {
  await page.goto('/teams/1?tab=autonomy')
  await expect(page.getByText(/Last Leader assessment:/).first()).toBeVisible()
  const line = (await page.getByText(/Last Leader assessment:/).first().innerText()).replace(/\s+/g, ' ')
  expect(line).toMatch(/\((\d+ min ago|\d+ h ago|just now)\)/)
  expect(line).not.toMatch(/minutes ago|hours ago/)
})

test('@active Plan launch shows the plan and asks for no key', async ({ page }) => {
  await page.goto('/teams/1?tab=roster')
  await page.getByRole('button', { name: 'Plan launch' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Launch Plan' })).toBeVisible()
  await expect(dialog).toContainText(/\d+ reuse, \d+ adopt, \d+ spawn/)
  await expect(dialog.getByLabel('Director key')).toHaveCount(0)
  await expectControlsInView(dialog)
  await dialog.getByRole('button', { name: 'Close' }).first().click()
  await expect(dialog).toHaveCount(0)
})

// #3282: a long plan scrolls inside the dialog, and the title and the buttons stay in view. The plan and the answer to
// the launch are made up, so no agent starts.
for (const viewport of [{ width: 1280, height: 720 }, { width: 390, height: 844 }]) {
  test(`@active a launch plan of 8 members keeps its controls in view at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport)
    const members = Array.from({ length: 8 }, (_, index) => ({
      slot_id: index + 1, slot_name: `Member ${index + 1}`, provider: 'claude-code', repo_id: 'fixture', repo_path: '/fixture',
      repo_name: 'fixture', action: 'spawn', status: 'ready', reasons: ['No matching session'],
    }))
    await page.route('**/api/v1/agent-teams/presets/1/plan-launch', (route) => route.fulfill({ json: {
      preset_id: 1, preset_name: 'Release crew', plan_hash: 'fixture-plan-hash', generated_at: '2026-12-01T10:00:00Z', can_launch: true,
      items: members, reuse_count: 0, adopt_count: 0, spawn_count: 8, skipped_count: 0, blocked_count: 0,
    } }))
    const launches: { confirm_plan_hash?: string }[] = []
    await page.route('**/api/v1/agent-teams/presets/1/launch', (route) => {
      launches.push(route.request().postDataJSON())
      return route.fulfill({ json: {
        launch_id: 71, preset_id: 1, preset_name: 'Release crew', plan_hash: 'fixture-plan-hash', status: 'completed',
        launched_at: '2026-12-01T10:00:00Z', completed_at: '2026-12-01T10:00:05Z',
        items: members.map((member) => ({ ...member, status: 'spawned' })),
      } })
    })
    await page.goto('/teams/1?tab=roster')
    await page.getByRole('button', { name: 'Plan launch' }).click()
    const dialog = page.getByRole('dialog', { name: 'Launch Plan' })
    const list = dialog.getByRole('region', { name: 'Launch plan members' })
    const [first, last] = ['Member 1', 'Member 8'].map((name) => list.getByText(name, { exact: true }))
    await expect(first).toBeInViewport({ ratio: 1 })
    await expect(last).not.toBeInViewport()
    await expectControlsInView(dialog)

    await list.hover()
    await page.mouse.wheel(0, 5000)
    await expect(last).toBeInViewport({ ratio: 1 })
    await expect(first).not.toBeInViewport()
    await expectControlsInView(dialog)

    // By keyboard: from the list, then on to the buttons.
    await expect(list).toHaveAttribute('tabindex', '0')
    await list.focus()
    await page.keyboard.press('Home')
    await expect(first).toBeInViewport({ ratio: 1 })
    await page.keyboard.press('End')
    await expect(last).toBeInViewport({ ratio: 1 })
    const launch = dialog.getByRole('button', { name: 'Launch', exact: true })
    await page.keyboard.press('Tab')
    await expect(dialog.getByRole('button', { name: 'Close' }).first()).toBeFocused()
    await page.keyboard.press('Tab')
    await expect(launch).toBeFocused()

    await list.evaluate((element) => { element.scrollTop = 0 })
    await launch.press('Enter')
    await expect(list.getByText('Launch #71: completed')).toBeInViewport({ ratio: 1 })
    expect(launches.map((request) => request.confirm_plan_hash)).toEqual(['fixture-plan-hash'])
    await expectControlsInView(dialog)
    await dialog.getByRole('button', { name: 'Close' }).last().click()
    await expect(dialog).toHaveCount(0)
  })
}

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the Teams roster and the not-found page meet AA contrast and are keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    for (const route of ['/teams/1?tab=roster', '/teams/abc']) {
      await page.goto(route)
      await expect(page.getByRole('heading', { name: 'Teams', exact: true })).toBeVisible()
      const failures = await contrastFailures(page.locator('main'))
      expect(failures, `${route}: ${JSON.stringify(failures)}`).toEqual([])
    }
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}
