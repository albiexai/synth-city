import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'

// #537: the setup wizard asks a signed-in person for no key, and step 1 can be
// completed without typing a path or a branch name.
// The seed's team folders (sample-app, quiet-lib) are the choices for step 1.
// Design reference: screen 09 (add a repository).
// Active since #537.

test('@active opening the wizard shows no dialog and asks for no key', async ({ page }) => {
  await page.goto('/repositories/new')
  await expect(page.locator('main').getByText(/^(Set up|Add) a repository$/i).first()).toBeVisible()
  await page.waitForLoadState('networkidle').catch(() => undefined)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('main').getByText(/Director key|Enter key/i)).toHaveCount(0)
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

// #3504: the step that starts the agents and switches on the factory has an address, and two pages link to it.
test('@active a saved setup can be left and opened again from the repository page', async ({ page }) => {
  const main = page.locator('main')
  const finish = 'Finish setup: start the agents and switch on'
  const saved = main.getByRole('heading', { name: 'Saved configuration' })
  // The seed's quiet team (2) has one disabled repository (2). The instance's checkouts are outside its HOME, so
  // it cannot save one: hide that record until the page saves, and answer the save with it.
  const team = 2
  const scope = 2
  let created = false
  const list = `**/api/v1/agent-teams/presets/${team}/github-scopes`
  await page.route(list, async route => {
    if (route.request().method() === 'POST') {
      created = true
      const response = await route.fetch({ method: 'GET', postData: '' })
      const { scopes } = await response.json() as { scopes: { id: number }[] }
      return route.fulfill({ status: 201, json: scopes.find(item => item.id === scope) })
    }
    return created ? route.fallback() : route.fulfill({ json: { scopes: [] } })
  })
  await page.route('**/api/v1/agent-teams/configuration-observation', async route => {
    const response = await route.fetch()
    const body = await response.json() as { scopes: { id: number }[] }
    if (!created) body.scopes = body.scopes.filter(item => item.id !== scope)
    await route.fulfill({ response, json: body })
  })
  // The instance has no GitHub.
  await page.route('**/api/v1/factory/setup-preflight', route => route.fulfill({
    json: { status: 'ready', observed_at: new Date().toISOString(), checks: {} },
  }))

  await page.goto('/repositories/new')
  await main.getByRole('textbox', { name: 'GitHub repository' }).fill('example-org/quiet-lib')
  const checkout = main.getByRole('combobox', { name: 'Local checkout' })
  const quietLib = checkout.locator('option', { hasText: /^quiet-lib \(/ })
  await expect(quietLib).toHaveCount(1)
  await checkout.selectOption((await quietLib.getAttribute('value'))!)
  await main.getByRole('button', { name: 'Continue to configuration' }).click()
  await main.getByRole('combobox', { name: 'Team setup' }).selectOption('existing')
  await main.getByRole('combobox', { name: 'Team', exact: true }).selectOption(String(team))
  await main.getByRole('button', { name: 'Continue', exact: true }).click()
  await main.getByRole('button', { name: 'Skip optional steps' }).click()
  await main.getByRole('checkbox', { name: /Save configuration only/ }).check()
  await main.getByRole('button', { name: 'Save configuration', exact: true }).click()
  await expect(saved).toBeVisible()
  await expect(page).toHaveURL(new RegExp(`/repositories/new\\?scope_id=${scope}$`))

  await page.reload()
  await expect(saved).toBeVisible()

  await page.goto(`/teams/${team}?tab=autonomy`)
  await expect(main.getByRole('link', { name: finish })).toHaveAttribute('href', `/repositories/new?scope_id=${scope}`)
  await page.goto(`/repositories/${scope}`)
  await main.getByRole('link', { name: finish }).click()
  await expect(saved).toBeVisible()
  await expect(main.getByText(`Repository record #${scope} is disabled.`, { exact: false })).toBeVisible()
  await main.getByRole('button', { name: 'Refresh access and label check' }).click()
  await expect(main.getByText(/Current result/)).toBeVisible()
  await main.getByRole('button', { name: 'Review current activation and overlap' }).click()
  await expect(main.getByRole('button', { name: 'Enable this scope' })).toBeVisible()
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
