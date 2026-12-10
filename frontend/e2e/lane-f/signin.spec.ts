import { spawn, type ChildProcess } from 'node:child_process'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import type { Page, Request } from '@playwright/test'
import { expect, test, type Guard } from '../support/guard'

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
// Each of these is a credential on its own; a request carries at most one of them.
const CREDENTIAL_HEADERS = ['x-synth-city-user-session', 'x-synth-city-operator-token', 'authorization', 'x-synth-city-terminal-token']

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
test.use({ baseURL: origin })

test.beforeAll(async () => {
  test.setTimeout(120_000)
  root = path.join(mkdtempSync(path.join(tmpdir(), 'deck-e2e-signin-')), 'root')
  const env: NodeJS.ProcessEnv = {}
  for (const [key, value] of Object.entries(process.env)) if (!key.startsWith('SYNTH_CITY_')) env[key] = value
  instance = spawn('bash', [script], {
    env: { ...env, E2E_PORT: String(port), E2E_ROOT: root, E2E_SIGNIN: '1', E2E_SKIP_BUILD: '1', E2E_NO_TMUX: '1' },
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

// The app-wide reads (ProjectContext: projects and presets; ProviderContext: providers) start before anyone has
// signed in, so a factory with sign-in on answers them 401 and they are read again after sign-in. A follow-up decides
// whether they should wait; until then only these, credential-less and before sign-in, are declared (#2202).
const READS_BEFORE_SIGNIN = /^\/api\/v1\/(projects|providers|agent-teams\/presets)$/

async function signInAndOut(page: Page, guard: Guard, account: 'E2E Admin' | 'E2E Member', login: string, role: string) {
  const credentials = recordCredentials(page)
  guard.expectSigninRequired('GET', READS_BEFORE_SIGNIN)
  // The sign-in page itself, as a page without a credential reaches it. (That redirect is covered in
  // tests/auth.test.tsx: an anonymous /teams load also sends page reads that this guard would refuse.)
  await page.goto('/sign-in?returnTo=%2Fteams')
  await page.getByRole('button', { name: 'Sign in with GitHub' }).click()
  // The fake GitHub's account page, on the instance's own origin.
  await page.getByRole('link', { name: account }).click()
  await expect(page).toHaveURL(new RegExp(`^${origin}/teams$`))
  await expect(page.getByRole('heading', { name: 'Teams', exact: true })).toBeVisible()
  await expect(page.getByRole('group', { name: `Signed in as ${login}, ${role}` })).toBeVisible()
  // Signed in: from here every response, sign-out included, is judged as usual.
  guard.signedIn()
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page).toHaveURL(/\/sign-in$/)
  await expect(page.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
  expect(credentials.length).toBeGreaterThan(0)
  expect(credentials.filter(names => names.length > 1), 'a request carried more than one credential').toEqual([])
  return credentials
}

test('@active sign in with GitHub, see the Teams page and sign out (an admin, desktop)', async ({ page, guard }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const credentials = await signInAndOut(page, guard, 'E2E Admin', 'e2e-admin', 'admin')
  expect(credentials.some(names => names.includes('x-synth-city-user-session')), 'the session was sent').toBe(true)
})

test('@active sign in with GitHub, see the Teams page and sign out (a member, 390 px)', async ({ page, guard }) => {
  // A member is refused the launch options, an admin read, which the Teams page asks for whoever signs in. Which
  // controls a member sees is step 3's work; the refusal is the server's answer here.
  guard.expectStatus('GET', /\/api\/v1\/providers\/[a-z-]+\/launch-options$/, 403)
  await page.setViewportSize({ width: 390, height: 844 })
  await signInAndOut(page, guard, 'E2E Member', 'e2e-member', 'member')
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
  expect(overflow).toBe(0)
})
