import type { Page } from '@playwright/test'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { AS_ADMIN } from '../support/person'
import { expectKeyboardReachable } from '../support/keyboard'
import { REFUSED_KEY_READS, submitKeyOnSignIn } from '../support/director-key'

// #541 (merged, PR #658): the new-session dialog has no token field and needs
// no typed path. A member cannot open it, and a refused key reaches no control
// for it (#2665). No journey here starts a session on the instance.
// Design reference: screen 11 (new session).
// @active since #541 merged into release/v3.1 (PR #658).

const SPAWN = /\/api\/v1\/agent-bridge\/sessions(\?|$)/
const WRONG_KEY = 'e2e-wrong-director-key-000000000000'

async function sessionCount(page: Page): Promise<number> {
  const response = await page.request.get('/api/v1/agent-bridge/sessions', AS_ADMIN)
  expect(response.ok()).toBe(true)
  const body = await response.json() as unknown[] | { sessions?: unknown[] }
  return (Array.isArray(body) ? body : body.sessions ?? []).length
}

async function openDialog(page: Page) {
  await page.goto('/agent-bridge')
  await expect(page.getByText('Sessions (8)')).toBeVisible()
  await page.getByRole('button', { name: 'New session' }).click()
  const dialog = page.getByRole('dialog', { name: /New session/ })
  await expect(dialog).toBeVisible()
  return dialog
}

async function chooseFolder(page: Page, dialog: import('@playwright/test').Locator): Promise<void> {
  // The folder is a choice (a select of the known folders), not a text box.
  await dialog.getByRole('combobox', { name: 'Folder' }).click()
  await page.getByRole('option', { name: /sample-app/ }).first().click()
}

function spawnRequests(page: Page): string[] {
  const seen: string[] = []
  page.on('request', request => {
    if (request.method() === 'POST' && SPAWN.test(request.url())) seen.push(request.url())
  })
  return seen
}

test('@active the dialog has no token field and needs no typed path', async ({ page }) => {
  const dialog = await openDialog(page)
  await expect(dialog.locator('input[type="password"]')).toHaveCount(0)
  await expect(dialog.getByLabel(/token|key/i)).toHaveCount(0)
  await expect(dialog.getByRole('textbox', { name: /path|folder|directory/i })).toHaveCount(0)
  await chooseFolder(page, dialog)
  await expect(dialog.getByRole('combobox', { name: 'Folder' })).toContainText('sample-app')
})

test.describe('a member', () => {
  test.use({ person: 'member' })

  test('@active cannot open the new-session dialog, and starts no session', async ({ page }) => {
    const spawns = spawnRequests(page)
    await page.goto('/agent-bridge')
    await expect(page.getByText('Sessions (8)')).toBeVisible()
    const before = await sessionCount(page)
    await expect(page.getByRole('button', { name: 'Only an admin can do this.' }).first()).toBeDisabled()
    await expect(page.getByRole('button', { name: 'New session' })).toHaveCount(0)
    expect(spawns, 'no spawn request').toEqual([])
    expect(await sessionCount(page)).toBe(before)
  })
})

test.describe('nobody', () => {
  test.use({ person: 'nobody' })

  test('@active with a refused key reaches no new-session control and starts no session', async ({ page, guard }) => {
    guard.expectStatus('GET', REFUSED_KEY_READS, 401)
    const spawns = spawnRequests(page)
    const before = await sessionCount(page)
    await page.goto('/sign-in?returnTo=%2Fagent-bridge')
    await submitKeyOnSignIn(page, WRONG_KEY)
    await expect(page.getByText('That key was rejected. Check it and try again.')).toBeVisible()
    await expect(page.getByRole('button', { name: 'New session' })).toHaveCount(0)
    expect(spawns, 'no spawn request').toEqual([])
    expect(await sessionCount(page)).toBe(before)
  })
})

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the new-session dialog meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    const dialog = await openDialog(page)
    const failures = await contrastFailures(dialog)
    expect(failures, JSON.stringify(failures)).toEqual([])
    await expectKeyboardReachable(page, dialog, 3)
  })
}
