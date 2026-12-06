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
    { name: 'operator_token', secret: true, value: null, is_set: true, source: 'dotenv', restart_needed: false, pending_value: null, pending_change: false },
    { name: 'installation_check_interval_seconds', secret: false, value: '600', is_set: true, source: 'default', restart_needed: true, pending_value: '1200', pending_change: false },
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

  test(`@active the Settings in force tab fits 390 px and meets AA contrast in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await serve(page)
    await page.goto('/installation?tab=settings')
    await expect(page.getByText('installation_check_interval_seconds')).toBeVisible()
    await expect(page.getByText('Restart needed: backend/.env now says 1200')).toBeVisible()
    await expectNoSidewaysScroll(page)
    const failures = await contrastFailures(page.locator('main'))
    expect(failures.map(f => `"${f.text}" ${f.ratio}:1`)).toEqual([])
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
