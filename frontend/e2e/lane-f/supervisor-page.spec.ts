import { expect, test } from '../support/guard'
import { AS_ADMIN } from '../support/person'
import type { SupervisorSession } from '../../src/features/supervisor/types'

// S6b (#2380): a Supervisor belongs to a signed-in user. The emergency key is nobody's account, so with it the page says
// what it needs and offers no launch. The page fits a phone, with no sideways scroll.
// Two launch journeys use synthetic responses. The last one starts a real Supervisor on the instance (#3547).

test.use({ viewport: { width: 390, height: 844 }, person: 'member' })

test.describe('with the emergency key', () => {
  test.use({ person: 'key' })

  test('@active the Supervisor page asks for an account of its own and offers no launch', async ({ page }) => {
    await page.goto('/supervisor')
    await expect(page.getByRole('heading', { name: 'Supervisor sessions need sign-in' })).toBeVisible()
    await expect(page.getByText('Sign in with your own account. The Director key cannot own a Supervisor.')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Launch' })).toHaveCount(0)
    const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }))
    expect(widths.document, 'the page is wider than the viewport').toBeLessThanOrEqual(widths.viewport)
    await page.waitForLoadState('networkidle')
  })
})

test('@active Supervisor launch shows the selected team and harness model choices', async ({ page, guard }) => {
  guard.expectStatus('POST', /\/api\/v1\/supervisor-sessions$/, 409)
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
    return route.fulfill({ json: { default_model: `${prefix}-default`, default_effort: 'high', permission_modes: ['unattended', 'ask'], team_models: [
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
  await expect(dialog.getByRole('radio', { name: 'Work without asking' })).toBeChecked()
  await dialog.getByText('Ask in the terminal').click()
  const submitted = page.waitForRequest((request) => request.method() === 'POST' && request.url().endsWith('/api/v1/supervisor-sessions'))
  await dialog.getByRole('button', { name: 'Launch' }).click()
  expect((await submitted).postDataJSON()).toEqual({ preset_id: 6, scope_id: 16, provider: 'codex-cli', model: null, permission_mode: 'ask' })
  await expect(dialog.getByRole('alert')).toContainText('A team you chose has another Supervisor')
})

test('@active an external Supervisor is shown, and its team cannot be chosen for a launch', async ({ page }) => {
  await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
    user_id: 1, github_login: 'fixture-director', display_name: 'Fixture Director', role: 'member',
    is_bootstrap: false, credential: 'session', directed_preset_ids: [5, 6],
  } }))
  await page.route('**/api/v1/agent-teams/presets', (route) => route.fulfill({ json: { presets: [
    { id: 5, name: 'Release team' }, { id: 6, name: 'Docs team' },
  ] } }))
  await page.route('**/api/v1/agent-teams/presets/*/github-scopes', (route) => route.fulfill({ json: { scopes: [] } }))
  await page.route('**/api/v1/supervisor-sessions/launch-options?*', (route) => route.fulfill({ json: {
    default_model: null, default_effort: null, permission_modes: ['unattended'], team_models: [],
  } }))
  await page.route('**/api/v1/supervisor-sessions/teams', (route) => route.fulfill({ json: {
    checked_at: '2026-12-16T08:10:00Z', teams: [{
      preset_id: 5, team_name: 'Release team', supervisor_name: 'Night watch of the release campaign', is_default: false,
      external: true, status: 'late', checked_at: '2026-12-16T08:00:00Z', next_check_at: '2026-12-16T08:05:00Z', taken: true,
    }],
  } }))

  await page.goto('/supervisor')
  await expect(page.getByRole('heading', { name: 'You have no managed Supervisor' })).toBeVisible()
  const section = page.getByRole('region', { name: 'External and default Supervisors' })
  await expect(section.getByText('check-in overdue by 5 min')).toBeVisible()
  await expect(section.getByRole('link', { name: 'Release team' })).toHaveAttribute('href', '/teams/5')
  for (const width of [390, 1280]) {
    await page.setViewportSize({ width, height: 844 })
    const wider = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    expect(wider, `sideways scroll at ${width}px`).toBeLessThanOrEqual(0)
  }
  await page.getByRole('button', { name: 'Launch' }).click()
  const dialog = page.getByRole('dialog', { name: 'Launch your Supervisor' })
  await expect(dialog.getByRole('option', { name: 'Release team (taken: Night watch of the release campaign)' })).toHaveJSProperty('disabled', true)
  await expect(dialog.getByRole('combobox', { name: /^Team/ })).toHaveValue('6')
})

test('@active a stopped Supervisor can launch with another compatible model', async ({ page }) => {
  const previous: SupervisorSession = {
    id: 21, actor_id: 3, owner_user_id: 1, preset_id: 5, scope_id: 16, provider: 'codex-cli', model: 'fixture-incompatible',
    effort: 'high', created_at: '2026-12-16T07:40:00Z', started_at: '2026-12-16T07:42:00Z', ended_at: '2026-12-16T08:00:00Z',
    end_reason: 'stopped', my_role: 'type', state: 'stopped', can_restart: true, can_resume: true,
  }
  let rows = [previous]
  await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
    user_id: 1, github_login: 'fixture-director', display_name: 'Fixture Director', role: 'member',
    is_bootstrap: false, credential: 'session', directed_preset_ids: [5, 6],
  } }))
  await page.route('**/api/v1/agent-teams/presets', (route) => route.fulfill({ json: { presets: [
    { id: 6, name: 'Docs team' }, { id: 5, name: 'Release team' },
  ] } }))
  await page.route('**/api/v1/agent-teams/presets/5/github-scopes', (route) => route.fulfill({ json: { scopes: [
    { id: 15, preset_id: 5, repo_owner: 'example', repo_name: 'first' },
    { id: 16, preset_id: 5, repo_owner: 'example', repo_name: 'previous' },
  ] } }))
  await page.route('**/api/v1/supervisor-sessions/launch-options?*', (route) => route.fulfill({ json: {
    default_model: 'fixture-compatible', default_effort: 'high', permission_modes: ['unattended', 'ask'], team_models: [
      { model: 'fixture-compatible', slot_names: ['Leader'], selectable: true },
      { model: 'fixture-incompatible', slot_names: ['Other platform'], selectable: false },
    ],
  } }))
  await page.route('**/api/v1/supervisor-sessions', (route) => {
    if (route.request().method() === 'POST') {
      const next: SupervisorSession = { ...previous, id: 22, model: 'fixture-compatible', state: 'starting', ended_at: null, end_reason: null }
      rows = [next, previous]
      return route.fulfill({ status: 201, json: next })
    }
    return route.fulfill({ json: rows })
  })

  await page.goto('/supervisor')
  await page.getByRole('button', { name: 'Launch with other settings' }).click()
  const dialog = page.getByRole('dialog', { name: 'Launch your Supervisor' })
  await expect(dialog.getByRole('combobox', { name: /^Team/ })).toHaveValue('5')
  await expect(dialog.getByRole('combobox', { name: /^Repository/ })).toHaveValue('16')
  await expect(dialog.getByRole('combobox', { name: /^Harness/ })).toHaveValue('codex-cli')
  const model = dialog.getByRole('combobox', { name: /^Model/ })
  await expect(dialog.getByRole('option', { name: 'fixture-incompatible (Other platform) — different launch configuration' })).toHaveJSProperty('disabled', true)
  await expect(model).toHaveValue('fixture-incompatible')
  await expect(dialog.getByRole('button', { name: 'Launch' })).toBeDisabled()
  await model.selectOption('fixture-compatible')
  const submitted = page.waitForRequest((request) => request.method() === 'POST' && request.url().endsWith('/api/v1/supervisor-sessions'))
  await dialog.getByRole('button', { name: 'Launch' }).click()
  expect((await submitted).postDataJSON()).toEqual({ preset_id: 5, scope_id: 16, provider: 'codex-cli', model: 'fixture-compatible', permission_mode: 'ask' })
  await expect(page.getByRole('region', { name: 'Supervisor status: Your Supervisor' }).getByText('Starting')).toBeVisible()
  await expect(dialog).toHaveCount(0)
})

test.describe('as an admin', () => {
  test.use({ person: 'admin' })

  test('@active the removal of a Director offers an admin to stop their Supervisor, and the dialog fits', async ({ page }) => {
    let serves = [5]
    await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
      user_id: 1, github_login: 'fixture-admin', display_name: 'Fixture Admin', role: 'admin',
      is_bootstrap: false, credential: 'session', directed_preset_ids: [5],
    } }))
    await page.route('**/api/v1/users', (route) => route.fulfill({ json: [
      { id: 1, display_name: 'Fixture Admin' }, { id: 2, display_name: 'Mina Patel' },
    ] }))
    await page.route('**/api/v1/agent-teams/presets/5/directors**', (route) => {
      if (route.request().method() === 'DELETE') { serves = []; return route.fulfill({ status: 204 }) }
      return route.fulfill({ json: { created_by_user_id: 1, directors: [1, ...(serves.length ? [2] : [])].map((id) => ({
        user_id: id, display_name: id === 1 ? 'Fixture Admin' : 'Mina Patel', added_at: '2026-12-01T10:00:00Z', added_by_user_id: 1,
      })) } })
    })
    await page.route('**/api/v1/supervisor-sessions', (route) => route.fulfill({ json: [
      { id: 21, actor_id: 3, owner_user_id: 2, preset_id: 5, state: 'running', my_role: 'watch', serves },
    ] }))
    await page.route('**/api/v1/supervisor-sessions/21/stop', (route) => route.fulfill({ json: { id: 21, state: 'stopped' } }))

    await page.goto('/teams/5#directors')
    await page.getByRole('button', { name: 'Remove Mina Patel as a Director' }).click()
    const dialog = page.getByRole('dialog', { name: 'Remove Mina Patel as a Director?' })
    await expect(dialog.getByText(/After the removal it serves no team, but it keeps running/)).toBeVisible()
    for (const width of [1280, 390]) {
      await page.setViewportSize({ width, height: 844 })
      const edge = (await dialog.boundingBox())!
      for (const button of await dialog.getByRole('button').all()) {
        await expect(button).toBeInViewport({ ratio: 1 })
        const box = (await button.boundingBox())!
        expect(box.x >= edge.x && box.x + box.width <= edge.x + edge.width, `inside the dialog at ${width}px`).toBe(true)
      }
    }
    await dialog.getByRole('button', { name: 'Remove and stop the Supervisor' }).click()
    await expect(page.getByRole('dialog', { name: 'Mina Patel is removed as a Director' }).getByText('The Supervisor is stopped.')).toBeVisible()
  })
})

test.describe('with the instance itself', () => {
  test.use({ viewport: { width: 1280, height: 900 }, person: 'admin' })
  test.skip(process.env.E2E_NO_TMUX === '1', 'E2E_NO_TMUX=1: the instance has no tmux server')

  test.afterEach(async ({ request }) => {
    // Other journeys need this team without a Supervisor.
    expect((await request.put('/api/v1/agent-teams/presets/2/supervisor', { ...AS_ADMIN, data: { actor_id: null } })).ok()).toBe(true)
  })

  test('@active a Supervisor starts on plain tmux, takes input, restarts and stops', async ({ page }) => {
    // Without WebGL the terminal draws its rows as elements, so the test can read them.
    await page.addInitScript(() => {
      const real = HTMLCanvasElement.prototype.getContext
      HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, kind: string, ...rest: unknown[]) {
        return kind.startsWith('webgl') ? null : Reflect.apply(real, this, [kind, ...rest])
      } as typeof real
    })
    await page.goto('/supervisor')
    await page.getByRole('button', { name: 'Launch' }).click()
    const dialog = page.getByRole('dialog', { name: 'Launch your Supervisor' })
    await dialog.getByRole('combobox', { name: /^Team/ }).selectOption({ label: 'Quiet team' })
    await dialog.getByRole('button', { name: 'Launch' }).click()
    await expect(dialog).toHaveCount(0)
    const status = page.getByRole('region', { name: /^Supervisor status:/ })
    await expect(status.getByText('Running', { exact: true })).toBeVisible()

    await page.getByRole('button', { name: 'Open your terminal' }).click()
    const terminal = page.getByRole('region', { name: 'Supervisor terminal' })
    await expect(terminal.getByText('Connected', { exact: true })).toBeVisible()
    await expect(terminal.locator('.xterm-rows')).toContainText('claude e2e fake ready')
    await terminal.getByRole('button', { name: 'Type', exact: true }).click()
    await expect(terminal.getByText('You are typing in this tab.')).toBeVisible()
    await terminal.locator('.xterm-helper-textarea').focus()
    await page.keyboard.type('hello supervisor')
    await expect(terminal.locator('.xterm-rows')).toContainText('hello supervisor')

    await status.getByRole('button', { name: 'Stop' }).click()
    await expect(status.getByText('Stopped', { exact: true })).toBeVisible()
    await status.getByRole('button', { name: 'Start fresh' }).click()
    await expect(status.getByText('Running', { exact: true })).toBeVisible()
    await status.getByRole('button', { name: 'Stop' }).click()
    await expect(status.getByText('Stopped', { exact: true })).toBeVisible()
  })
})
