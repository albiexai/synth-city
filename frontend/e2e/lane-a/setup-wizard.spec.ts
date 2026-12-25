import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { enterDirectorKey } from '../support/director-key'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'

// #537: the setup wizard asks for the Director key only when it is needed,
// step 1 can be completed without typing a path or a branch name, and a
// cancelled key dialog leaves a clear way to enter the key later.
// The seed's team folders (sample-app, quiet-lib) are the choices for step 1.
// Design reference: screen 09 (add a repository).
// Active since #537.

test('@active opening the wizard shows no dialog', async ({ page }) => {
  await page.goto('/repositories/new')
  await expect(page.locator('main').getByText(/^(Set up|Add) a repository$/i).first()).toBeVisible()
  await page.waitForLoadState('networkidle').catch(() => undefined)
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('@active repository setup saves a disabled scope and reports a rejected submission', async ({ page, guard }) => {
  const main = page.locator('main')
  const scopes = /\/api\/v1\/agent-teams\/presets\/1\/github-scopes$/
  const savedId = 9101
  const rejected = 'The repository setup was rejected.'
  const submissions: { repo_name: string; enabled: boolean }[] = []
  guard.expectStatus('POST', scopes, 422)
  await page.route(scopes, route => {
    if (route.request().method() !== 'POST') return route.fallback()
    const body = route.request().postDataJSON()
    submissions.push({ repo_name: body.repo_name, enabled: body.enabled })
    return body.repo_name === 'setup-rejected'
      ? route.fulfill({ status: 422, json: { detail: rejected } })
      : route.fulfill({ status: 201, json: { ...body, id: savedId, preset_id: 1 } })
  })

  const fillSetup = async (repo: string) => {
    await page.goto('/repositories/new')
    await expect(main.getByRole('textbox', { name: /path|branch/i })).toHaveCount(0)
    await main.getByRole('textbox', { name: 'GitHub repository' }).fill(`example-org/${repo}`)
    // By name, not by position: until the lists arrive, position 1 is "Other path…" (#2995).
    const checkout = main.getByRole('combobox', { name: 'Local checkout' })
    const sampleApp = checkout.locator('option', { hasText: /^sample-app \(/ })
    await expect(sampleApp).toHaveCount(1)
    await checkout.selectOption((await sampleApp.getAttribute('value'))!)
    await expect(main.getByRole('combobox', { name: 'Branch', exact: true })).toHaveValue('origin/HEAD')
    await main.getByRole('button', { name: 'Continue to configuration' }).click()
    await main.getByRole('combobox', { name: 'Team setup' }).selectOption('existing')
    await main.getByRole('combobox', { name: 'Team', exact: true }).selectOption('1')
    await main.getByRole('button', { name: 'Continue', exact: true }).click()
    await main.getByRole('button', { name: 'Skip optional steps' }).click()
    await main.getByRole('checkbox', { name: /Save configuration only/ }).check()
    await main.getByRole('button', { name: 'Save configuration', exact: true }).click()
  }

  await fillSetup('setup-accepted')
  await enterDirectorKey(page)
  await expect(main.getByRole('heading', { name: 'Saved configuration' })).toBeVisible()
  await expect(main.getByText(`Repository record #${savedId} is disabled.`, { exact: false })).toBeVisible()

  await fillSetup('setup-rejected')
  await expect(main.getByRole('alert')).toHaveText(rejected)
  await expect(main.getByRole('button', { name: 'Save configuration', exact: true })).toBeEnabled()
  expect(submissions).toEqual([
    { repo_name: 'setup-accepted', enabled: false },
    { repo_name: 'setup-rejected', enabled: false },
  ])
})

test('@active a cancelled key dialog leaves a clear way to enter the key later', async ({ page }) => {
  await page.goto('/repositories/new')
  const main = page.locator('main')
  const askForKey = main.getByRole('button', { name: /Director key|unlock|enter (the )?key/i }).first()
  await askForKey.click()
  await page.getByRole('dialog').getByRole('button', { name: /cancel/i }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(main.getByRole('button', { name: /Director key|unlock|enter (the )?key/i }).first()).toBeVisible()
})

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the wizard meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await page.goto('/repositories/new')
    await expect(page.locator('main').getByText(/^(Set up|Add) a repository$/i).first()).toBeVisible()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    const failures = await contrastFailures(page.locator('main'))
    expect(failures, JSON.stringify(failures)).toEqual([])
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}
