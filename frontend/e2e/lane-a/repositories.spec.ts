import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'
import { SESSIONS } from '../support/person'

// #536: Repositories is the single home for repository setup and settings.
// Settings are viewed and edited in one place only; there is one flow to add a
// repository; no repository page shows a copy of the Work table or an internal
// scope number in its title.
// Design reference: screens 07 (list), 08 (repository page), 09 (add).
// Active since #536.

test('@active repository settings are viewed and edited only on the repository page', async ({ page }) => {
  await page.goto('/repositories/1')
  await expect(page.locator('main').getByRole('heading', { name: /example-org\/sample-app/ }).first()).toBeVisible()
  await expect(page.locator('main').getByRole('button', { name: /edit|save/i }).first()).toBeVisible()
  await page.goto('/teams/1?tab=autonomy')
  await expect(page.locator('main')).toBeVisible()
  await page.waitForLoadState('networkidle').catch(() => undefined)
  await expect(page.locator('main').getByRole('button', { name: /edit (repository|scope|watched)|save (repository|scope)/i })).toHaveCount(0)
  await expect(page.locator('main a[href="/repositories/1"]').first()).toBeVisible()
})

test('@active there is one flow to add a repository', async ({ page }) => {
  await page.goto('/repositories')
  await expect(page.locator('main a[href="/repositories/new"]').first()).toBeVisible()
  await page.goto('/teams/1?tab=autonomy')
  await page.waitForLoadState('networkidle').catch(() => undefined)
  await expect(page.locator('main').getByRole('button', { name: /add (a )?(repository|scope|watched repo)/i })).toHaveCount(0)
})

test('@active a repository page shows no Work table copy and no scope number in its title', async ({ page }) => {
  await page.goto('/repositories/1')
  const title = page.locator('main').getByRole('heading').first()
  await expect(title).toBeVisible()
  await expect(title).not.toContainText(/scope\s*\d+/i)
  expect(await page.title()).not.toMatch(/scope\s*\d+/i)
  await expect(page.locator('main table').filter({ hasText: /Add the CSV export button/ })).toHaveCount(0)
  await expect(page.locator('main a[href^="/work?"]').first()).toBeVisible()
})

// #1420: a saved repository shows the charter templates with its own current plan limit, and follows a change.
test('@active a saved repository shows its charter templates with the current plan limit', async ({ page }) => {
  let limit = 45
  await page.route('**/api/v1/agent-teams/presets/*/github-scopes', async route => {
    const response = await route.fetch()
    const body = await response.json() as { scopes: Array<{ id: number, max_plan_estimate_minutes?: number | null }> }
    body.scopes = body.scopes.map(scope => scope.id === 1 ? { ...scope, max_plan_estimate_minutes: limit } : scope)
    await route.fulfill({ response, json: body })
  })

  for (const minutes of [45, 30]) {
    limit = minutes
    await page.goto('/repositories/1')
    const templates = page.getByRole('region', { name: 'Charter templates' })
    await expect(templates).toContainText(`Plan limit in the templates${minutes} minutes`)
    await templates.getByText('Leader template').click()
    await expect(templates.getByLabel('Leader charter template')).toContainText(`${minutes} active minutes`)
    await expect(templates.getByLabel('Leader charter template')).not.toContainText('60 active minutes')
    await expect(templates.getByRole('button')).toHaveCount(0)
  }
})

test('@active Teams links to scoped workspace states and wait reasons at desktop and 390 px', async ({ page }) => {
  const longPath = '/fixture/' + 'long-worktree-path-'.repeat(12)
  await page.route('**/api/v1/agent-teams/github-scopes/1/workspaces/readiness', async route => {
    expect(route.request().method()).toBe('GET')
    expect(route.request().headers()['x-synth-city-user-session']).toBe(SESSIONS.admin)
    await route.fulfill({
      json: {
        scope_id: 1,
        workspaces: [
          { workspace_id: 1, path: longPath, state: 'free', reason: null, leased_issue_number: null },
          { workspace_id: 2, path: '/fixture/leased', state: 'leased', reason: null, leased_issue_number: 42 },
          { workspace_id: 3, path: '/fixture/blocked', state: 'blocked', reason: 'repository_identity_mismatch', leased_issue_number: null },
          { workspace_id: 4, path: '/fixture/missing', state: 'missing', reason: 'workspace_missing', leased_issue_number: null },
        ],
        waiting_items: [{ work_item_id: 85, issue_number: 56, reason: 'no_free_workspace' }],
      },
    })
  })

  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto('/teams/1?tab=autonomy')
  await page.getByRole('link', { name: 'Workspaces for example-org/sample-app' }).click()
  await expect(page).toHaveURL(/\/repositories\/1#workspaces$/)
  const card = page.getByRole('region', { name: 'Workspaces' })
  await expect(card).toBeFocused()
  await card.getByRole('button', { name: 'Load workspace status' }).click()

  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 900 })
    for (const label of ['Free', 'Leased to #42', 'Blocked', 'Missing', 'repository_identity_mismatch', 'No workspace is free.']) {
      await expect(card.getByText(label, { exact: true })).toBeVisible()
    }
    await expect(card.getByRole('link', { name: '#56' })).toHaveAttribute('href', '/work/85')
    const fits = await card.evaluate(element =>
      element.scrollWidth <= element.clientWidth &&
      document.documentElement.scrollWidth <= document.documentElement.clientWidth,
    )
    expect(fits, `Workspace status fits at ${width} px`).toBe(true)
  }
})

test('@active the ready labels of other factories are set with their limits, at desktop and 390 px', async ({ page, guard }) => {
  guard.expectStatus('PATCH', /\/agent-teams\/github-scopes\/1$/, 422)
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/repositories/1')
    const settings = page.locator('main')
    await expect(settings.getByText('Two factories with the same label still both start.')).toBeVisible()
    await settings.getByRole('button', { name: /^Edit labels and routing for/ }).click()

    const dialog = page.getByRole('dialog')
    const field = dialog.getByLabel('Ready labels of other factories')
    await field.scrollIntoViewIfNeeded()
    await expect(field).toBeVisible()
    await expect(field).toHaveAccessibleDescription(/Set it in both factories\. Two factories with the same label still both start\./)
    expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth), `dialog fits at ${width} px`).toBe(true)

    if (width === 390) {  // once: the server refuses the own ready label in any letters, so this writes nothing
      await field.fill((await dialog.getByLabel('Dispatch label').inputValue()).toUpperCase())
      await dialog.getByRole('button', { name: 'Save repo' }).click()
      await expect(dialog.getByText('Your own ready label is not a label of another factory.')).toBeVisible()
    }
    await dialog.getByRole('button', { name: 'Cancel' }).click()
  }
})

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active Repositories meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    for (const route of ['/repositories', '/repositories/1']) {
      await page.goto(route)
      await expect(page.locator('main').getByRole('heading').first()).toBeVisible()
      const failures = await contrastFailures(page.locator('main'))
      expect(failures, `${route}: ${JSON.stringify(failures)}`).toEqual([])
    }
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}
