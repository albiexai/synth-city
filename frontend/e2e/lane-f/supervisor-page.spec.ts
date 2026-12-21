import { expect, test } from '../support/guard'

// S6b (#2380): a Supervisor belongs to a signed-in user. On a factory with sign-in off, which is how the e2e instance
// runs, Supervisor is not in the navigation, and the route says why. The page fits a phone, with no sideways scroll.
// The signed-in launch journey uses synthetic responses and never starts a real Supervisor.

test.use({ viewport: { width: 390, height: 844 } })

test('@active with sign-in off, Supervisor is not in the navigation and its route says it needs sign-in', async ({ page }) => {
  await page.goto('/supervisor')
  await expect(page.getByRole('heading', { name: 'Supervisor sessions need sign-in' })).toBeVisible()
  await expect(page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', { name: 'Supervisor' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Launch' })).toHaveCount(0)
  const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }))
  expect(widths.document, 'the page is wider than the viewport').toBeLessThanOrEqual(widths.viewport)
})

test('@active Supervisor launch shows the selected team and harness model choices', async ({ page, guard }) => {
  guard.expectStatus('POST', /\/api\/v1\/supervisor-sessions$/, 409)
  await page.addInitScript(() => sessionStorage.setItem('synthCityUserSession', 'synthetic-launch-fixture-session'))
  await page.route('**/api/v1/auth/status', (route) => route.fulfill({ json: { signin_enabled: true, device_flow_enabled: false } }))
  await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
    user_id: 1, github_login: 'fixture-director', display_name: 'Fixture Director', role: 'member',
    is_bootstrap: false, credential: 'session', directed_preset_ids: [5, 6],
  } }))
  await page.route('**/api/v1/agent-teams/presets', (route) => route.fulfill({ json: { presets: [
    { id: 5, name: 'Release team' }, { id: 6, name: 'Docs team' },
  ] } }))
  await page.route('**/api/v1/agent-teams/presets/*/github-scopes', (route) => {
    const presetId = Number(new URL(route.request().url()).pathname.split('/').at(-2))
    return route.fulfill({ json: { scopes: [{ id: presetId + 10, preset_id: presetId, repo_owner: 'example', repo_name: 'fixture' }] } })
  })
  await page.route('**/api/v1/supervisor-sessions/launch-options?*', (route) => {
    const query = new URL(route.request().url()).searchParams
    const prefix = `${query.get('preset_id')}-${query.get('provider')}`
    return route.fulfill({ json: { default_model: `${prefix}-default`, default_effort: 'high', team_models: [
      { model: `${prefix}-default`, slot_names: ['Leader'], selectable: true },
      { model: `${prefix}-worker`, slot_names: ['Builder', 'Reviewer'], selectable: true },
      { model: `${prefix}-other`, slot_names: ['Other platform'], selectable: false },
    ] } })
  })
  await page.route('**/api/v1/providers/*/launch-options', (route) => route.fulfill({ json: {
    model_options: [{ value: 'gpt-5.5', label: 'Placeholder example' }],
  } }))
  await page.route('**/api/v1/supervisor-sessions', (route) => route.request().method() === 'POST'
    ? route.fulfill({ status: 409, json: { detail: 'team_has_other_supervisor' } }) : route.fulfill({ json: [] }))

  await page.goto('/supervisor')
  await page.getByRole('button', { name: 'Launch' }).click()
  const dialog = page.getByRole('dialog', { name: 'Launch your Supervisor' })
  await expect(dialog.getByRole('option', { name: 'Team default: 5-claude-code-default (high)' })).toHaveCount(1)
  const model = dialog.getByRole('combobox', { name: /^Model/ })
  await model.selectOption('5-claude-code-worker')
  await dialog.getByRole('combobox', { name: /^Team/ }).selectOption('6')
  await dialog.getByRole('combobox', { name: /^Harness/ }).selectOption('codex-cli')
  await expect(dialog.getByRole('option', { name: 'Team default: 6-codex-cli-default (high)' })).toHaveCount(1)
  await expect(dialog.getByRole('option', { name: '6-codex-cli-worker (Builder, Reviewer)' })).toHaveCount(1)
  await expect(dialog.getByRole('option', { name: '6-codex-cli-other (Other platform) — different launch configuration' })).toHaveJSProperty('disabled', true)
  await expect(dialog.getByRole('option', { name: /Placeholder example|5-claude-code-worker/ })).toHaveCount(0)
  await expect(model).toHaveValue('')
  const submitted = page.waitForRequest((request) => request.method() === 'POST' && request.url().endsWith('/api/v1/supervisor-sessions'))
  await dialog.getByRole('button', { name: 'Launch' }).click()
  expect((await submitted).postDataJSON()).toEqual({ preset_id: 6, scope_id: 16, provider: 'codex-cli', model: null })
  await expect(dialog.getByRole('alert')).toContainText('A team you chose has another Supervisor')
})
