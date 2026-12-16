import type { Page } from '@playwright/test'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'

// IH-4a: the Installation page does not scroll sideways at 390 px, and its text meets AA contrast in both
// themes, on the Checks tab and on the Settings in force tab. The reads are served in the browser, with long
// names and fix text, so the page is tested with content the instance does not have.

test.use({ viewport: { width: 390, height: 844 } })

const NOW = () => new Date().toISOString()
const LONG = 'secrets.env_credentials_for_a_very_long_check_identifier_that_must_wrap_inside_the_card'
const checks = () => ({
  mode: 'dedicated', layout: { source: 'file', path: '/etc/synth-city/layout.toml', errors: ['agent_user: required field missing'] },
  cache_state: 'fresh', checked_at: NOW(), interval_seconds: 600, counts: { required_failing: 1, unknown: 1, warn: 1, pass: 1 },
  results: [
    { id: LONG, subject: 'tmux:synth-team-9', area: 'secrets', severity: 'required', state: 'fail', summary: 'A credential is in a tmux environment',
      evidence: { variable: 'OPERATOR_TOKEN' }, checked_at: NOW(),
      fix: { kind: 'command', text: 'agent-tmux set-environment -u -t synth-team-9-with-a-long-session-name OPERATOR_TOKEN_NAME_THAT_IS_LONG', action_id: null } },
    { id: 'github.agent_token_rights', subject: null, area: 'github', severity: 'required', state: 'unknown', summary: 'Agent token rights could not be read', evidence: {}, fix: null, checked_at: NOW() },
    { id: 'services.backup_age', subject: null, area: 'services', severity: 'recommended', state: 'warn', summary: 'Backup is old', evidence: {}, checked_at: NOW(),
      fix: { kind: 'info', text: 'Create a fresh backup from the operator interface.', action_id: null } },
    { id: 'layout.mode', subject: null, area: 'layout', severity: 'required', state: 'pass', summary: 'Layout mode is set', evidence: {}, fix: null, checked_at: NOW() },
  ],
})
const settings = () => ({
  dotenv: 'ok', restart_needed: 1, rows: [
    { name: 'operator_token', env_name: 'OPERATOR_TOKEN', env_line: 'OPERATOR_TOKEN=', secret: true, value: null, is_set: true, source: 'dotenv', restart_needed: false, pending_value: null, pending_change: false },
    { name: 'installation_check_interval_seconds', env_name: 'INSTALLATION_CHECK_INTERVAL_SECONDS', env_line: 'INSTALLATION_CHECK_INTERVAL_SECONDS=600', secret: false, value: '600', is_set: true, source: 'default', restart_needed: true, pending_value: '1200', pending_change: false },
  ],
})

async function serve(page: Page): Promise<void> {
  await page.route('**/api/v1/installation/checks', route => route.fulfill({ json: checks() }))
  await page.route('**/api/v1/installation/settings', route => route.fulfill({ json: settings() }))
}

async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }))
  expect(widths.document, 'the page is wider than the viewport').toBeLessThanOrEqual(widths.viewport)
}

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the Checks tab fits 390 px and meets AA contrast in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await serve(page)
    await page.goto('/installation')
    await expect(page.getByRole('region', { name: 'Secrets' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Copy fix command' })).toBeVisible()
    await expectNoSidewaysScroll(page)
    const failures = await contrastFailures(page.locator('main'))
    expect(failures.map(f => `"${f.text}" ${f.ratio}:1`)).toEqual([])
  })

  test(`@active Settings in force copies with keyboard access at desktop and 390 px in the ${theme} theme`, async ({ page, context }) => {
    await useTheme(page, theme)
    await serve(page)
    await context.grantPermissions(['clipboard-read', 'clipboard-write'])
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/installation?tab=settings')
      await expect(page.getByText('installation_check_interval_seconds')).toBeVisible()
      await expect(page.getByText('Restart needed: backend/.env now says 1200')).toBeVisible()

      const secret = page.getByRole('button', { name: 'Copy .env line for OPERATOR_TOKEN (secret value omitted)' })
      await page.getByLabel('Filter').focus()
      await page.keyboard.press('Tab')
      await expect(secret).toBeFocused()
      await page.keyboard.press('Enter')
      await expect(page.getByText('Copied the .env line.')).toBeVisible()
      await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe('OPERATOR_TOKEN=')

      const interval = page.getByRole('button', { name: 'Copy .env line for INSTALLATION_CHECK_INTERVAL_SECONDS' })
      await interval.click()
      await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe('INSTALLATION_CHECK_INTERVAL_SECONDS=600')
      await expectNoSidewaysScroll(page)
      const failures = await contrastFailures(page.locator('main'))
      expect(failures.map(f => `"${f.text}" ${f.ratio}:1`)).toEqual([])
    }

    await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined }))
    await page.getByRole('button', { name: 'Copy .env line for INSTALLATION_CHECK_INTERVAL_SECONDS' }).click()
    const fallback = page.getByRole('textbox', { name: 'INSTALLATION_CHECK_INTERVAL_SECONDS .env line' })
    await expect(fallback).toHaveValue('INSTALLATION_CHECK_INTERVAL_SECONDS=600')
    await expect(fallback).toBeFocused()
    await expectNoSidewaysScroll(page)
  })
}

// #2135: a refused field name longer than the banner is wide wraps inside it instead of running past its edge.
test('@active a long refused field name wraps inside its banner at 390 px', async ({ page }) => {
  const long = 'github_continuation_proposal_expiry_seconds'
  await page.route('**/api/v1/installation/checks', route => route.fulfill({ json: checks() }))
  await page.route('**/api/v1/installation/settings', route => route.fulfill({
    json: { ...settings(), dotenv: 'invalid', invalid_fields: [long, 'port'], restart_needed: 0 } }))
  await page.goto('/installation?tab=settings')
  const banner = page.getByRole('status').filter({ hasText: 'would refuse' })
  const names = banner.getByText(`${long}, port`)
  await expect(names).toBeVisible()
  const [inner, outer] = [await names.boundingBox(), await banner.boundingBox()]
  expect(inner && outer, 'both boxes are measured').toBeTruthy()
  expect(inner!.x + inner!.width, 'the names end inside the banner').toBeLessThanOrEqual(outer!.x + outer!.width + 0.5)
  await expectNoSidewaysScroll(page)
})

// #2135: after a refused reread, the header line (mode and layout file) is removed with the checks.
test('@active a refused reread removes the header line', async ({ page, guard }) => {
  guard.expectStatus('GET', /\/api\/v1\/installation\/checks$/, 401)  // the refusal this test serves
  let refused = false
  await page.route('**/api/v1/installation/checks/refresh', route => route.fulfill({ json: { results: [] } }))
  await page.route('**/api/v1/installation/checks', route => refused
    ? route.fulfill({ status: 401, json: { detail: 'operator_token_required' } })
    : route.fulfill({ json: checks() }))
  await page.route('**/api/v1/installation/settings', route => route.fulfill({ json: settings() }))
  await page.goto('/installation')
  // The mode stays visible at every width (the layout path may be hidden on a phone, #2137), so the header
  // line is found by it.
  const header = page.getByText(/Dedicated mode ·/)
  await expect(header).toBeVisible()
  refused = true
  await page.getByRole('button', { name: 'Check now' }).click()
  await expect(page.getByRole('alert')).toContainText('Enter the Director key to continue.')
  await expect(header).toHaveCount(0)
})

test('@active the Installation entry is in the main navigation', async ({ page }) => {
  await serve(page)
  await page.goto('/')
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', { name: 'Installation' }).click()
  await expect(page).toHaveURL(/\/installation$/)
  await expect(page.getByRole('heading', { name: 'Installation', exact: true })).toBeVisible()
})

// #2137: on a phone the page matches the approved mockup. Required failing and Unknown come first, a full-width
// Check now is below them, then Warnings and Passing. From md up the header keeps its layout, with Check now at
// the top right. In both, only one Check now button is visible, so only one is in the accessibility tree.
async function boxes(page: Page) {
  const box = async (locator: ReturnType<Page['locator']>) => (await locator.boundingBox())!
  // The count labels are paragraphs. A state badge such as Unknown is a span, so it does not match.
  const tile = (label: string) => page.locator('p').filter({ hasText: new RegExp(`^${label}$`) }).locator('xpath=..')
  return {
    failing: await box(tile('Required failing')), unknown: await box(tile('Unknown')),
    warnings: await box(tile('Warnings')), passing: await box(tile('Passing')),
    check: await box(page.getByRole('button', { name: 'Check now' })),
  }
}

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the phone layout puts Check now full width between the counts in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await serve(page)
    await page.goto('/installation')
    await expect(page.getByRole('region', { name: 'Secrets' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Check now' }), 'one visible Check now button').toHaveCount(1)
    const b = await boxes(page)
    expect(b.failing.y).toBeLessThan(b.check.y)
    expect(Math.abs(b.failing.y - b.unknown.y), 'Required failing and Unknown share a row').toBeLessThan(2)
    expect(b.unknown.x).toBeGreaterThan(b.failing.x)
    expect(b.check.y).toBeGreaterThan(b.failing.y + b.failing.height - 1)
    expect(b.warnings.y).toBeGreaterThan(b.check.y + b.check.height - 1)
    expect(Math.abs(b.warnings.y - b.passing.y), 'Warnings and Passing share a row').toBeLessThan(2)
    // The button is as wide as the two counts above it.
    expect(Math.abs(b.check.x - b.failing.x)).toBeLessThan(2)
    expect(Math.abs(b.check.x + b.check.width - (b.unknown.x + b.unknown.width))).toBeLessThan(2)
    expect(b.check.height).toBeGreaterThanOrEqual(44)
    await expectNoSidewaysScroll(page)
  })
}

test.describe('from md up', () => {
  test.use({ viewport: { width: 1280, height: 900 } })
  test('@active the desktop layout keeps Check now at the top right and the four counts in one row', async ({ page }) => {
    await serve(page)
    await page.goto('/installation')
    await expect(page.getByRole('region', { name: 'Secrets' })).toBeVisible()
    await expect(page.getByRole('button', { name: 'Check now' }), 'one visible Check now button').toHaveCount(1)
    const b = await boxes(page)
    const heading = await page.getByRole('heading', { name: 'Installation', exact: true }).boundingBox()
    expect(b.check.x).toBeGreaterThan(900)
    expect(b.check.y).toBeLessThan(b.failing.y)
    expect(Math.abs(heading!.y - b.check.y)).toBeLessThan(40)
    for (const other of [b.unknown, b.warnings, b.passing]) expect(Math.abs(other.y - b.failing.y)).toBeLessThan(2)
  })
})

// #2137 (V1): the primary action stays on a phone while the counts are not shown: the first read is still
// running, and after the first read failed. It can be reached and used from the keyboard.
for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the phone keeps one keyboard-usable Check now during the first read and after an initial 503 in the ${theme} theme`, async ({ page, guard }) => {
    guard.expectStatus('GET', /\/api\/v1\/installation\/checks$/, 503) // the journey makes the first reads fail
    await useTheme(page, theme)
    let release: () => void = () => {}
    const held = new Promise<void>(resolve => { release = resolve })
    await page.route('**/api/v1/installation/checks', async route => {
      await held
      await route.fulfill({ status: 503, json: { detail: 'installation_checks_unknown' } })
    })
    let refreshes = 0
    await page.route('**/api/v1/installation/checks/refresh', route => { refreshes += 1; return route.fulfill({ json: { results: [] } }) })
    await page.goto('/installation')
    const check = page.getByRole('button', { name: 'Check now' })
    await expect(page.getByRole('heading', { name: 'Installation', exact: true })).toBeVisible()
    await expect(page.getByText('Loading the installation checks…')).toBeVisible()
    for (const state of ['while the first read runs', 'after the first read failed']) {
      if (state === 'after the first read failed') {
        release()
        await expect(page.getByRole('alert')).toContainText('The checks could not finish')
      }
      await expect(check, `one visible Check now ${state}`).toHaveCount(1)
      await expect(check).toBeVisible()
      const before = refreshes
      await check.focus()
      await expect(check).toBeFocused()
      await page.keyboard.press('Enter')
      await expect.poll(() => refreshes, `Enter runs the checks ${state}`).toBe(before + 1)
    }
    await expectNoSidewaysScroll(page)
  })
}

// #2229 (IH-4b-4): a one-click fix previews first, in a dialog that fits 390 px. With sign-in on, a signed-in admin
// can run fixes without an operator key, and a signed-in member sees one line instead of the page (H8).
const person = (role: 'admin' | 'member') => ({
  id: 31, user_id: 31, github_login: `fixture-${role}`, github_user_id: 71, display_name: `Fixture ${role}`, role,
  github_avatar_url: null, is_bootstrap: false, directed_preset_ids: [], last_signed_in_at: null, credential: 'session',
})

async function signIn(page: Page, role: 'admin' | 'member'): Promise<void> {
  await page.addInitScript(() => sessionStorage.setItem('synthCityUserSession', 'synthetic-installation-fixture-session'))
  await page.route('**/api/v1/auth/status', route => route.fulfill({ json: { signin_enabled: true, device_flow_enabled: false } }))
  await page.route('**/api/v1/auth/me', route => route.fulfill({ json: person(role) }))
}

const ACTION_TEXT = 'Re-evaluate activation readiness for the repository scope with the longest name in this factory'

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the fix preview dialog fits 390 px and meets AA contrast in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await signIn(page, 'admin')
    const withAction = { ...checks(), operator_key_configured: false }
    withAction.results.push({
      id: 'scope.readiness', subject: 'scope:7', area: 'scope', severity: 'recommended', state: 'warn', summary: 'Readiness is out of date',
      evidence: {}, checked_at: NOW(), fix: { kind: 'action', text: ACTION_TEXT, action_id: 'rerun_activation_readiness:7' },
    } as never)
    await page.route('**/api/v1/installation/checks', route => route.fulfill({ json: withAction }))
    await page.route('**/api/v1/installation/fixes/**', route => route.fulfill({
      json: { action_id: 'rerun_activation_readiness:7', description: 'Re-evaluate activation readiness for the selected repository scope.', scope_id: 7 },
    }))
    await page.goto('/installation')
    // A signed-in admin needs no operator key, so there is no keyless notice.
    await expect(page.getByRole('note', { name: 'Fixes need a key' })).toHaveCount(0)
    await page.getByRole('button', { name: 'Preview fix' }).click()
    const dialog = page.getByRole('dialog', { name: 'Preview fix' })
    await expect(dialog.getByText('Re-evaluate activation readiness for the selected repository scope.')).toBeVisible()
    await expect(dialog.getByRole('button', { name: 'Run fix' })).toBeEnabled()
    await expectNoSidewaysScroll(page)
    const box = (await dialog.boundingBox())!
    expect(box.x).toBeGreaterThanOrEqual(0)
    expect(box.x + box.width).toBeLessThanOrEqual(390)
    const failures = await contrastFailures(dialog)
    expect(failures.map(f => `"${f.text}" ${f.ratio}:1`)).toEqual([])
  })
}

test('@active a signed-in member sees that only admins can view the installation, and the page reads nothing', async ({ page }) => {
  await signIn(page, 'member')
  const reads: string[] = []
  await page.route('**/api/v1/installation/**', route => { reads.push(route.request().url()); return route.fulfill({ status: 403, json: { detail: { code: 'admin_required' } } }) })
  await page.goto('/installation')
  await expect(page.getByRole('status').filter({ hasText: 'Only admins can view the installation.' })).toBeVisible()
  await expect(page.getByRole('tablist', { name: 'Installation sections' })).toHaveCount(0)
  expect(reads).toEqual([])
})

// #2129: the Connect a phone card. Only an admin session asks for the code, because the browser sends no Director key on
// that read. Sign-in off (the instance here has a key) must ask for nothing, or the guard fails on a 401.
const PHONE = {
  available: true,
  payload: 'synth-city://factory?url=https%3A%2F%2Fmy-machine.tail1234.ts.net&id=7d444840-9dc0-4f2e-8d6a-1b3f5c9e0a11&v=1',
  svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8" class="segno"><path stroke="#000" d="M1 1.5h6m-6 1h1m4 0h1m-6 1h1m4 0h1m-6 1h6"/></svg>',
}

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active an admin session sees the Connect a phone card on the Settings in force tab at 390 px in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await signIn(page, 'admin')
    await serve(page)
    await page.route('**/api/v1/installation/connect-phone', route => route.fulfill({ json: PHONE }))
    await page.goto('/installation?tab=settings')
    const card = page.getByRole('region', { name: 'Connect a phone' })
    await expect(card).toBeVisible()
    await expect(card.getByLabel('Connection text')).toHaveValue(PHONE.payload)
    await expect.poll(() => card.getByRole('img').evaluate((image: HTMLImageElement) => image.complete && image.naturalWidth > 0)).toBe(true)
    await expect(card.getByLabel('Connection text').evaluate((text: HTMLTextAreaElement) => text.scrollHeight <= text.clientHeight)).resolves.toBe(true)
    await expectNoSidewaysScroll(page)
    const failures = await contrastFailures(card)
    expect(failures.map(f => `"${f.text}" ${f.ratio}:1`)).toEqual([])
  })
}

test('@active the Settings in force tab asks for no code with sign-in off, also after a click from the Checks tab', async ({ page }) => {
  const asked: string[] = []
  page.on('request', request => { if (request.url().includes('/installation/connect-phone')) asked.push(request.url()) })
  await serve(page)
  await page.goto('/installation?tab=settings')
  await expect(page.getByText('installation_check_interval_seconds')).toBeVisible()
  await expect(page.getByRole('region', { name: 'Connect a phone' })).toHaveCount(0)
  await page.getByRole('tab', { name: 'Checks' }).click()
  await page.getByRole('tab', { name: 'Settings in force' }).click()
  await expect(page.getByText('installation_check_interval_seconds')).toBeVisible()
  expect(asked).toEqual([])
})
