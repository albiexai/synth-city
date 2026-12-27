import { randomBytes } from 'crypto'
import path from 'path'
import { fileURLToPath } from 'url'
import { defineConfig, devices } from '@playwright/test'
import { BOTH_PROJECTS_SPECS, SIGNED_IN_SPECS } from './e2e/signed-in-specs'
import type { Person } from './e2e/support/person'
import { resolvePorts } from './e2e/support/ports'
import { E2E_LOCALE, E2E_TIMEZONE } from './e2e/support/time'

// Each project has its own isolated Albiex Synth City instance, which serves the built UI and the API on one origin.
// scripts/e2e-instance.sh owns its temporary HOME, database and tmux server.
// Free ports and a run token, chosen once in the main process. Workers load
// this config again and inherit the values through process.env.
const ports = await resolvePorts(process.env)
process.env.E2E_PORT = String(ports.port)
process.env.E2E_ISOLATION_PORT = String(ports.isolationPort)
process.env.E2E_SIGNED_IN_PORT = String(ports.signedInPort)
process.env.E2E_RUN_TOKEN ||= randomBytes(16).toString('hex')
const origin = (port: number) => `http://127.0.0.1:${port}`
const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

// One seed clock per run, shared by the instance (seed) and the journeys.
// The start of the current UTC hour keeps seeded data inside recent windows.
if (!process.env.E2E_SEED_NOW) {
  const now = new Date()
  now.setUTCMinutes(0, 0, 0)
  process.env.E2E_SEED_NOW = now.toISOString()
}

/** One instance. Playwright starts them one after the other, so the second one uses the build of the first. */
const instance = (port: number, env: Record<string, string>) => ({
  command: `bash ${path.join(repoRoot, 'scripts', 'e2e-instance.sh')}`,
  url: `${origin(port)}/health`,
  reuseExistingServer: !!process.env.E2E_REUSE_INSTANCE,
  timeout: 240_000,
  stdout: 'pipe' as const,
  stderr: 'pipe' as const,
  gracefulShutdown: { signal: 'SIGTERM' as const, timeout: 10_000 },
  env: {
    E2E_PORT: String(port),
    E2E_SEED_NOW: process.env.E2E_SEED_NOW!,
    E2E_RUN_TOKEN: process.env.E2E_RUN_TOKEN!,
    ...env,
  },
})
const signedInLog = process.env.E2E_BACKEND_LOG?.replace(/(\.log)?$/, '-signed-in.log') ?? ''
const desktop = devices['Desktop Chrome']

export default defineConfig<{ person: Person }>({
  testDir: './e2e',
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: 0,
  timeout: 30_000,
  expect: { timeout: 10_000 },
  reporter: process.env.CI
    ? [['list'], ['html', { open: 'never' }], ['json', { outputFile: 'test-results/results.json' }]]
    : [['list']],
  use: {
    locale: E2E_LOCALE,
    timezoneId: E2E_TIMEZONE,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    serviceWorkers: 'block',
  },
  // Beside each other until SI-C11: a spec runs in one of the two projects, or in both when it is listed for both.
  projects: [
    { name: 'chromium', testIgnore: SIGNED_IN_SPECS, use: { ...desktop, baseURL: origin(ports.port) } },
    { name: 'signed-in', testMatch: [...SIGNED_IN_SPECS, ...BOTH_PROJECTS_SPECS], use: { ...desktop, baseURL: origin(ports.signedInPort), person: 'admin' } },
  ],
  webServer: [
    instance(ports.port, { E2E_SIGNIN: process.env.E2E_SIGNIN ?? '0', E2E_SIGNIN_REQUIRED: '0' }),
    instance(ports.signedInPort, { E2E_SIGNIN: '0', E2E_SIGNIN_REQUIRED: '1', E2E_SKIP_BUILD: '1', E2E_ROOT: '', E2E_BACKEND_LOG: signedInLog }),
  ],
})
