import { spawn, type ChildProcess } from 'node:child_process'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import type { Page, Request } from '@playwright/test'
import { useTheme } from '../support/contrast'
import { CREDENTIAL_HEADERS, expect, test } from '../support/guard'

// #2202 (S2-d2): sign in with GitHub, see the Teams page and sign out, on a factory with sign-in on. GitHub is the
// same-origin fake from #2200 (scripts/e2e/fake_github.py), so nothing leaves the instance.
//
// The run's own instance has sign-in off, so this spec starts a second, isolated instance with E2E_SIGNIN=1 on the
// port playwright.config.ts reserves for a second instance (E2E_ISOLATION_PORT; g0/isolation.spec.ts uses it too, and
// the run has one worker, so the two never overlap). It stops only the process it started.

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..', '..')
const script = path.join(repoRoot, 'scripts', 'e2e-instance.sh')
const port = Number(process.env.E2E_ISOLATION_PORT)
const origin = `http://127.0.0.1:${port}`

let instance: ChildProcess | undefined
let root = ''

function alive(child: ChildProcess): boolean {
  return child.exitCode === null && child.signalCode === null
}

async function waitForHealth(url: string, deadlineMs: number): Promise<void> {
  const until = Date.now() + deadlineMs
  while (Date.now() < until) {
    try {
      if ((await fetch(url)).ok) return
    } catch {
      // not up yet
    }
    await new Promise(r => setTimeout(r, 250))
  }
  throw new Error(`the sign-in instance did not answer ${url}`)
}

test.describe.configure({ mode: 'serial' })
test.use({ baseURL: origin, person: 'nobody' })

test.beforeAll(async () => {
  test.setTimeout(120_000)
  root = path.join(mkdtempSync(path.join(tmpdir(), 'deck-e2e-signin-')), 'root')
  const env: NodeJS.ProcessEnv = {}
  for (const [key, value] of Object.entries(process.env)) if (!key.startsWith('SYNTH_CITY_')) env[key] = value
  instance = spawn('bash', [script], {
    env: { ...env, E2E_PORT: String(port), E2E_ROOT: root, E2E_SIGNIN: '1', E2E_SIGNIN_REQUIRED: '1', E2E_SKIP_BUILD: '1', E2E_NO_TMUX: '1' },
    stdio: ['ignore', 'ignore', 'pipe'],
  })
  let stderr = ''
  instance.stderr?.on('data', chunk => { stderr += String(chunk) })
  await waitForHealth(`${origin}/health`, 90_000).catch(err => { throw new Error(`${err.message}\n${stderr}`) })
})

test.afterAll(async () => {
  // Only the process this spec started, and only while it still runs.
  if (instance && alive(instance)) {
    const exited = new Promise<void>(resolve => instance!.once('exit', () => resolve()))
    instance.kill('SIGTERM')
    await Promise.race([exited, new Promise(r => setTimeout(r, 20_000))])
    if (alive(instance)) instance.kill('SIGKILL')
  }
  if (root) rmSync(path.dirname(root), { recursive: true, force: true })
})

/** Every request the page sends, by its credential headers. */
function recordCredentials(page: Page): string[][] {
  const seen: string[][] = []
  page.on('request', (request: Request) => {
    const headers = request.headers()
    seen.push(CREDENTIAL_HEADERS.filter(name => name in headers))
  })
  return seen
}

async function signInAndOut(page: Page, account: 'E2E Admin' | 'E2E Member', login: string, role: string, checkTeams?: () => Promise<void>) {
  const credentials = recordCredentials(page)
  // #2221: the app-wide reads wait for a session, so nothing answers 401 before sign-in.
  const refused: string[] = []
  page.on('response', response => { if (response.status() === 401) refused.push(`${response.request().method()} ${new URL(response.url()).pathname}`) })
  // The sign-in page itself, as a page without a credential reaches it. (That redirect is covered in
  // tests/auth.test.tsx: an anonymous /teams load also sends page reads that this guard would refuse.)
  await page.goto('/sign-in?returnTo=%2Fteams')
  await expect(page.getByRole('button', { name: 'Sign in with GitHub' })).toBeVisible()
  await page.waitForLoadState('networkidle')
  expect(refused, 'a request answered 401 before sign-in').toEqual([])
  await page.getByRole('button', { name: 'Sign in with GitHub' }).click()
  // The fake GitHub's account page, on the instance's own origin.
  await page.getByRole('link', { name: account }).click()
  await expect(page).toHaveURL(new RegExp(`^${origin}/teams$`))
  await expect(page.getByRole('heading', { name: 'Teams', exact: true })).toBeVisible()
  await expect(page.getByRole('group', { name: `Signed in as ${login}, ${role}` })).toBeVisible()
  await checkTeams?.()
  await page.getByRole('button', { name: 'Sign out options' }).click()
  await page.getByRole('menuitem', { name: 'Sign out', exact: true }).click()
  await expect(page).toHaveURL(/\/sign-in$/)
  await expect(page.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
  expect(credentials.length).toBeGreaterThan(0)
  expect(credentials.filter(names => names.length > 1), 'a request carried more than one credential').toEqual([])
  return credentials
}

test('@active an admin can read repository workspace status with a session', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const credentials = await signInAndOut(page, 'E2E Admin', 'e2e-admin', 'admin', async () => {
    await page.goto('/repositories/1#workspaces')
    const workspaces = page.getByRole('region', { name: 'Workspaces' })
    await workspaces.getByRole('button', { name: 'Load workspace status' }).click()
    await expect(workspaces.getByRole('heading', { name: 'Waiting for a workspace' })).toBeVisible()
    await expect(page.getByRole('dialog', { name: 'Director key' })).toHaveCount(0)
  })
  expect(credentials.some(names => names.includes('x-synth-city-user-session')), 'the session was sent').toBe(true)
})

for (const width of [1440, 390]) {
  for (const theme of ['light', 'dark'] as const) {
    test(`@active a member reads the Teams roster at ${width}px in ${theme} without admin requests`, async ({ page }) => {
      const adminReads: string[] = []
      const mailReads = new Set<string>()
      page.on('request', (request) => {
        const { pathname } = new URL(request.url())
        if (pathname === '/api/v1/agent-mail/team' || pathname === '/api/v1/agent-mail/messages') mailReads.add(pathname)
        if (request.method() === 'GET' &&
          (pathname === '/api/v1/projects' || pathname === '/api/v1/agent-mail/install/status' ||
            pathname.endsWith('/workspaces/readiness') || /^\/api\/v1\/providers\/[^/]+\/launch-options$/.test(pathname))) adminReads.push(pathname)
      })
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 })
      await useTheme(page, theme)
      await signInAndOut(page, 'E2E Member', 'e2e-member', 'member', async () => {
        await page.goto('/teams/5')
        const header = page.getByLabel('Team: Docs crew', { exact: true })
        const edit = header.getByRole('button', { name: 'Edit team' })
        await expect(edit).toBeVisible()
        await expect(edit).toHaveAttribute('aria-disabled', 'true')
        await expect(edit).toHaveAccessibleDescription('You are not a Director of this team.')
        await expect(header.getByRole('button', { name: 'Duplicate team' })).toBeEnabled()
        await expect(page.getByRole('button', { name: 'Details for D2 Docs lead' })).toBeVisible()
        await edit.press('Enter')
        await edit.dispatchEvent('click')
        await expect(page.getByRole('region', { name: 'Edit team' })).toHaveCount(0)
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)

        await page.goto('/repositories/1#workspaces')
        const workspaceStatus = page.getByRole('button', { name: 'Load workspace status' })
        await expect(workspaceStatus).toHaveAttribute('aria-disabled', 'true')
        await expect(workspaceStatus).toHaveAccessibleDescription('You are not a Director of this team.')
        await workspaceStatus.press('Enter')
        await workspaceStatus.dispatchEvent('click')

        await page.goto('/agent-mail')
        await expect(page.getByRole('heading', { name: 'Agent Mail', exact: true })).toBeVisible()
        await expect.poll(() => mailReads.size).toBe(2)
        const write = page.getByRole('button', { name: 'Write a message' })
        await expect(write).toHaveAttribute('aria-disabled', 'true')
        await write.press('Enter')
        await write.dispatchEvent('click')
        await expect(page.getByRole('dialog')).toHaveCount(0)
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
      })
      expect(adminReads).toEqual([])
    })
  }
}
