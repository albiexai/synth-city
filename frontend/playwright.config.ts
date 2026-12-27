import { randomBytes } from 'crypto'
import path from 'path'
import { fileURLToPath } from 'url'
import { defineConfig, devices } from '@playwright/test'
import type { Person } from './e2e/support/person'
import { resolvePorts } from './e2e/support/ports'
import { E2E_LOCALE, E2E_TIMEZONE } from './e2e/support/time'

// The run has one isolated Albiex Synth City instance, which serves the built UI and the API on one origin.
// scripts/e2e-instance.sh owns its temporary HOME, database and tmux server.
// Free ports and a run token, chosen once in the main process. Workers load
// this config again and inherit the values through process.env.
const ports = await resolvePorts(process.env)
process.env.E2E_PORT = String(ports.port)
process.env.E2E_ISOLATION_PORT = String(ports.isolationPort)
process.env.E2E_RUN_TOKEN ||= randomBytes(16).toString('hex')
const origin = `http://127.0.0.1:${ports.port}`
const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

// One seed clock per run, shared by the instance (seed) and the journeys.
// The start of the current UTC hour keeps seeded data inside recent windows.
if (!process.env.E2E_SEED_NOW) {
  const now = new Date()
  now.setUTCMinutes(0, 0, 0)
  process.env.E2E_SEED_NOW = now.toISOString()
}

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
  // The page has the session of the seeded admin, unless a spec chooses another person.
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'], baseURL: origin, person: 'admin' } },
  ],
  webServer: {
    command: `bash ${path.join(repoRoot, 'scripts', 'e2e-instance.sh')}`,
    url: `${origin}/health`,
    reuseExistingServer: !!process.env.E2E_REUSE_INSTANCE,
    timeout: 240_000,
    stdout: 'pipe',
    stderr: 'pipe',
    gracefulShutdown: { signal: 'SIGTERM', timeout: 10_000 },
    env: {
      E2E_PORT: String(ports.port),
      E2E_SEED_NOW: process.env.E2E_SEED_NOW!,
      E2E_RUN_TOKEN: process.env.E2E_RUN_TOKEN!,
    },
  },
})
