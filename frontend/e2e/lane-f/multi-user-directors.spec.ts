import { spawn, type ChildProcess } from 'node:child_process'
import { once } from 'node:events'
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import type { Locator, Page, Request } from '@playwright/test'
import { useTheme } from '../support/contrast'
import { submitKeyOnSignIn } from '../support/director-key'
import { CREDENTIAL_HEADERS, expect, test, type Guard } from '../support/guard'
import { verifyInstance } from '../support/instance-identity'
import { watchEarlyReads } from '../support/person'

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..')
const signInOrigin = 'http://127.0.0.1:' + process.env.E2E_ISOLATION_PORT
const admin = { choice: 'E2E Admin', login: 'e2e-admin', role: 'admin' }
const existingMember = { choice: 'E2E Member', login: 'e2e-member', role: 'member' }
const newMember = { choice: 'E2E New Director', login: 'e2e-new-director', role: 'member' }
const teamA = 'Acceptance Team A'
const teamB = 'Acceptance Team B'
const sessionHeader = 'x-synth-city-user-session'
const keyHeader = 'x-synth-city-operator-token'
const teamsPath = '/api/v1/agent-teams/presets'
const usersPath = '/api/v1/users'

function credentialNames(request: Request) {
  const headers = request.headers()
  return CREDENTIAL_HEADERS.filter((header) => header in headers)
}

function recordCredentials(page: Page, guard: Guard) {
  const requests: { method: string; path: string; credentials: string[] }[] = []
  page.on('request', (request) => {
    const entry = { method: request.method(), path: new URL(request.url()).pathname, credentials: credentialNames(request) }
    requests.push(entry)
    if (entry.credentials.length > 1) guard.violations.push('Multiple credentials on ' + entry.method + ' ' + entry.path)
  })
  return {
    matching: (method: string, pathname: string) => requests.filter((request) => request.method === method && request.path === pathname),
    expectSingle: () => {
      expect(requests.length).toBeGreaterThan(0)
      expect(requests.filter(({ credentials }) => credentials.length > 1), 'requests with multiple credentials').toEqual([])
    },
  }
}

function waitForResponse(page: Page, method: string, pathname: string) {
  return page.waitForResponse((response) =>
    response.request().method() === method && new URL(response.url()).pathname === pathname,
  )
}

function startSignInInstance(root: string) {
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.startsWith('SYNTH_CITY_')))
  const child = spawn('bash', [path.join(repoRoot, 'scripts/e2e-instance.sh')], {
    env: { ...env, E2E_PORT: process.env.E2E_ISOLATION_PORT, E2E_ROOT: root,
      E2E_SIGNIN: '1', E2E_SIGNIN_REQUIRED: '1', E2E_SKIP_BUILD: '1', E2E_NO_TMUX: '1' },
    stdio: ['ignore', 'ignore', 'inherit'],
  })
  return child
}

async function stopSignInInstance(child: ChildProcess | undefined) {
  if (!child?.pid || child.exitCode !== null || child.signalCode !== null) return
  const exit = once(child, 'exit')
  child.kill('SIGTERM')
  const timeout = setTimeout(() => child.kill('SIGKILL'), 15_000)
  try {
    await exit
  } finally {
    clearTimeout(timeout)
  }
}

// A team page makes 3 heavy reads, and the server runs only 3 such reads at one time. Call this before the page load,
// and await it before the journey leaves the page or creates a team. Otherwise a read of the next team can get 429.
function teamReads(page: Page) {
  return Promise.all([
    /\/api\/v1\/factory\/work-items\?team_id=\d+&limit=1$/,
    /\/api\/v1\/factory\/work-items\?team_id=\d+&category=open&/,
    /\/api\/v1\/agent-teams\/presets\/\d+\/human-actions$/,
  ].map((url) => page.waitForResponse(url)))
}

async function openTeamPage(page: Page, url: string) {
  const read = teamReads(page)
  await page.goto(url)
  await read
}

async function signIn(page: Page, account: typeof admin) {
  await page.goto('/sign-in?returnTo=%2Fteams')
  await page.getByRole('button', { name: 'Sign in with GitHub' }).click()
  const read = teamReads(page)
  await page.getByRole('link', { name: account.choice, exact: true }).click()
  await expect(page).toHaveURL(/\/teams$/)
  await expect(page.getByRole('group', { name: 'Signed in as ' + account.login + ', ' + account.role })).toBeVisible()
  await read
}

async function signOut(page: Page) {
  const button = page.getByRole('button', { name: 'Sign out options' })
  await expect(button).toBeVisible()
  // Hovering over Sonner notifications pauses their dismissal timer.
  await page.mouse.move(0, 0)
  await expect(page.locator('[data-sonner-toast][data-type="success"]:visible')).toHaveCount(0)
  await button.click()
  await page.getByRole('menuitem', { name: 'Sign out', exact: true }).click()
  await expect(page).toHaveURL(/\/sign-in$/)
}

async function fitsViewport(page: Page) {
  const viewport = page.viewportSize()
  expect(viewport).not.toBeNull()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport!.width)
}

async function captureGuide(locator: Locator, filename: 'add-user.png' | 'team-directors.png') {
  if (process.env.E2E_S3D_GUIDE_IMAGES !== '1') return
  const directory = path.join(repoRoot, 'docs/public/images/users-and-team-directors')
  mkdirSync(directory, { recursive: true })
  await locator.screenshot({ path: path.join(directory, filename), animations: 'disabled' })
}

async function admitMember(page: Page, capture: boolean) {
  await page.goto('/users')
  await expect(page.getByRole('heading', { name: 'Users', exact: true })).toBeVisible()
  const directory = page.getByRole('table').or(page.getByRole('list', { name: 'Users', exact: true }))
  await expect(directory.getByText(newMember.login, { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Add user', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Add user' })
  await dialog.getByRole('textbox', { name: 'GitHub login' }).fill(newMember.login)
  await dialog.getByRole('button', { name: 'Check account' }).click()
  await expect(dialog.getByText(/GitHub account 4103/)).toBeVisible()
  if (capture) await captureGuide(dialog, 'add-user.png')
  await fitsViewport(page)

  const save = waitForResponse(page, 'POST', usersPath)
  await dialog.getByRole('button', { name: 'Add ' + newMember.login, exact: true }).click()
  const response = await save
  expect(response.status()).toBe(201)
  expect(credentialNames(response.request())).toEqual([sessionHeader])
  expect(await response.json()).toMatchObject({ github_login: newMember.login, github_user_id: 4103, role: 'member' })
  await expect(dialog).toBeHidden()
  await expect(directory.getByText(newMember.login, { exact: true })).toBeVisible()
}

async function createTeam(page: Page, name: string) {
  await openTeamPage(page, '/teams')
  await page.getByRole('button', { name: 'New team', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'New Agent Team' })
  await dialog.getByRole('textbox', { name: 'Name', exact: true }).fill(name)
  const save = waitForResponse(page, 'POST', teamsPath)
  await dialog.getByRole('button', { name: 'Create', exact: true }).click()
  const response = await save
  expect(response.ok()).toBe(true)
  expect(credentialNames(response.request())).toEqual([sessionHeader])
  const team: { id: number; name: string } = await response.json()
  expect(team.name).toBe(name)
  // An open dialog hides the rest of the page from the next step.
  await expect(dialog).toBeHidden()
  return team.id
}

function directorsPanel(page: Page) {
  return page.getByRole('region', { name: 'Directors', exact: true })
}

function directorEntry(page: Page, login: string) {
  return directorsPanel(page).getByRole('listitem').getByText(login, { exact: true })
}

async function addDirector(page: Page, login: string) {
  const panel = directorsPanel(page)
  const select = panel.getByRole('combobox', { name: 'Add a Director' })
  await select.selectOption({ label: login })
  await panel.getByRole('button', { name: 'Add', exact: true }).click()
  await expect(directorEntry(page, login)).toBeVisible()
}

async function removeDirector(page: Page, login: string) {
  const panel = directorsPanel(page)
  await panel.getByRole('button', { name: 'Remove ' + login + ' as a Director', exact: true }).click()
  const confirm = page.getByRole('dialog', { name: 'Remove ' + login + ' as a Director?' })
  await confirm.getByRole('button', { name: 'Remove Director', exact: true }).click()
  await expect(confirm).toBeHidden()
  await expect(directorEntry(page, login)).toHaveCount(0)
}

const campaigns = '/insights/retrospectives'

async function selectCampaignTeam(page: Page, team: number) {
  const select = page.getByRole('combobox', { name: 'Team to start', exact: true })
  await select.selectOption(String(team))
  await expect(select).toHaveValue(String(team))
}

async function startCampaign(page: Page, team: number) {
  const endpoint = '/api/v1/agent-teams/' + team + '/campaign'
  await page.goto(campaigns)
  await selectCampaignTeam(page, team)
  const preview = waitForResponse(page, 'GET', endpoint + '/start')
  await page.getByRole('button', { name: 'Start a campaign', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Start a campaign' })
  await expect(dialog).toBeVisible()
  expect(credentialNames((await preview).request())).toEqual([sessionHeader])
  await expect(page.getByRole('dialog', { name: 'Director key' })).toHaveCount(0)
  await fitsViewport(page)
  await dialog.getByLabel('GitHub selector').fill('label:team-acceptance')
  await dialog.getByLabel('Type START to confirm').fill('START')
  const start = waitForResponse(page, 'POST', endpoint)
  await dialog.getByRole('button', { name: 'Start campaign', exact: true }).click()
  const response = await start
  expect(response.status()).toBe(201)
  expect(credentialNames(response.request())).toEqual([sessionHeader])
  expect(await response.json()).toMatchObject({ preset_id: team, selector: 'label:team-acceptance', status: 'active' })
  await expect(dialog).toBeHidden()
  await expect(page.getByRole('row', { name: /team-acceptance/ })).toContainText('Live')
  await fitsViewport(page)
}

for (const width of [1440, 390]) {
  for (const theme of ['light', 'dark'] as const) {
    const viewport = { width, height: width === 390 ? 844 : 900 }

    test.describe('isolated sign-in at ' + width + 'px in ' + theme, () => {
      let instance: ChildProcess | undefined
      let directory = ''
      test.use({ baseURL: signInOrigin, viewport, person: 'nobody' })

      test.beforeAll(async () => {
        test.setTimeout(120_000)
        directory = mkdtempSync(path.join(tmpdir(), 'synth-city-s3d-'))
        instance = startSignInInstance(path.join(directory, 'root'))
        await expect.poll(async () => {
          try { return (await fetch(signInOrigin + '/health')).ok } catch { return false }
        }, { timeout: 90_000 }).toBe(true)
        await verifyInstance(signInOrigin, process.env.E2E_RUN_TOKEN)
      })

      test.afterAll(async () => {
        await stopSignInInstance(instance)
        if (directory) rmSync(directory, { recursive: true, force: true })
      })

      test('@active admitted member and admin exercise team Director authority', async ({ page, guard }) => {
        test.setTimeout(120_000)
        await useTheme(page, theme)
        const seen = recordCredentials(page, guard)

        await signIn(page, admin)
        await admitMember(page, width === 1440 && theme === 'light')
        const a = await createTeam(page, teamA)
        await page.goto('/teams/' + a + '#directors')
        await addDirector(page, newMember.login)
        await signOut(page)

        await signIn(page, existingMember)
        const b = await createTeam(page, teamB)
        await signOut(page)

        await signIn(page, newMember)
        await openTeamPage(page, '/teams/' + b + '#directors')
        const foreign = page.getByLabel('Team: ' + teamB, { exact: true })
        const edit = foreign.getByRole('button', { name: 'Edit team', exact: true })
        const remove = directorsPanel(page).getByRole('button', { name: 'Remove ' + existingMember.login + ' as a Director' })
        await expect(foreign.getByRole('heading', { name: teamB, exact: true })).toBeVisible()
        await expect(directorEntry(page, existingMember.login)).toBeVisible()
        for (const action of [edit, remove]) {
          await expect(action).toHaveAttribute('aria-disabled', 'true')
          await expect(action).toHaveAccessibleDescription('You are not a Director of this team.')
          await action.press('Enter')
          await action.dispatchEvent('click')
        }
        await expect(page.getByRole('region', { name: 'Edit team' })).toHaveCount(0)
        await expect(page.getByRole('dialog')).toHaveCount(0)
        await fitsViewport(page)

        await page.goto('/teams/' + a + '#directors')
        const panel = directorsPanel(page)
        await expect(directorEntry(page, newMember.login)).toBeVisible()
        await addDirector(page, existingMember.login)
        if (width === 390 && theme === 'light') await captureGuide(panel, 'team-directors.png')
        await removeDirector(page, existingMember.login)
        await removeDirector(page, admin.login)
        await panel.getByRole('button', { name: 'Remove yourself', exact: true }).click()
        const self = page.getByRole('dialog', { name: 'Remove yourself as a Director?' })
        guard.expectStatus('DELETE', new RegExp('/api/v1/agent-teams/presets/' + a + '/directors/\\d+$'), 409)
        const refused = page.waitForResponse((response) => response.request().method() === 'DELETE' && response.status() === 409)
        await self.getByRole('button', { name: 'Remove myself', exact: true }).click()
        expect(await (await refused).json()).toMatchObject({ detail: { code: 'last_team_director' } })
        await expect(self.getByRole('alert')).toContainText('A team needs at least one Director')
        await self.getByRole('button', { name: 'Cancel' }).click()
        await expect(directorEntry(page, newMember.login)).toBeVisible()
        await expect(directorEntry(page, existingMember.login)).toHaveCount(0)
        await fitsViewport(page)
        await startCampaign(page, a)
        await signOut(page)

        await signIn(page, admin)
        await page.goto(campaigns)
        await selectCampaignTeam(page, b)
        const start = page.getByRole('button', { name: 'Start a campaign', exact: true })
        await expect(start).toHaveAttribute('aria-disabled', 'true')
        await expect(start).toHaveAccessibleDescription('You are not a Director of this team.')
        const noPreview = '/api/v1/agent-teams/' + b + '/campaign/start'
        await start.press('Enter')
        await start.dispatchEvent('click')
        await expect(page.getByRole('dialog')).toHaveCount(0)
        expect(seen.matching('GET', noPreview)).toEqual([])
        await page.getByRole('link', { name: 'Add yourself as a Director', exact: true })
          .and(page.locator('[href="/teams/' + b + '#directors"]')).click()
        await directorsPanel(page).getByRole('button', { name: 'Add yourself as a Director' }).click()
        await expect(directorEntry(page, admin.login)).toBeVisible()
        await fitsViewport(page)
        await page.goBack()
        await selectCampaignTeam(page, b)
        await expect(start).toBeVisible()
        await expect(start).toBeEnabled()
        await expect(start).not.toHaveAttribute('aria-disabled')
        await fitsViewport(page)

        seen.expectSingle()
      })
    })

    test.describe('with the emergency key at ' + width + 'px in ' + theme, () => {
      test.use({ viewport, person: 'nobody' })

      test('@active the campaign preview uses only the key entered on the sign-in page', async ({ page, guard }) => {
        const leaves = watchEarlyReads(page)
        // Not useTheme(): its script also runs on the about:blank page that ends watchEarlyReads, which has no storage.
        await page.addInitScript((value) => { if (location.protocol === 'http:') localStorage.setItem('theme', value) }, theme)
        const seen = recordCredentials(page, guard)
        await page.goto('/sign-in?returnTo=' + encodeURIComponent(campaigns))
        await submitKeyOnSignIn(page)
        await expect(page).toHaveURL((url) => url.pathname === campaigns)
        // Docs crew is seeded and has no active campaign.
        await selectCampaignTeam(page, 5)
        const preview = waitForResponse(page, 'GET', '/api/v1/agent-teams/5/campaign/start')
        await page.getByRole('button', { name: 'Start a campaign', exact: true }).click()
        const response = await preview
        expect(response.status()).toBe(200)
        expect(credentialNames(response.request())).toEqual([keyHeader])
        // The key is known: the page does not ask for it a second time.
        await expect(page.getByRole('dialog', { name: 'Director key' })).toHaveCount(0)
        const dialog = page.getByRole('dialog', { name: 'Start a campaign' })
        await expect(dialog).toBeVisible()
        await fitsViewport(page)
        await expect(page.locator('html')).toHaveClass(theme)
        await dialog.getByRole('button', { name: 'Cancel' }).click()
        await expect(dialog).toBeHidden()
        seen.expectSingle()
        await page.waitForLoadState('networkidle')
        await leaves(guard, [])
      })
    })
  }
}
