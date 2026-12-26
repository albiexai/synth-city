import { execFile } from 'node:child_process'
import path from 'node:path'
import { attachGuard, expect, test } from '../support/guard'
import { ForeignInstanceError, verifyInstance } from '../support/instance-identity'

// Sign in with the one-time code of `synth-city sign-in`, on an instance without any GitHub setting. The code must not
// reach a trace, a report or a message: no step below has it in its title, and no assertion compares a text that holds it.

const origin = `http://localhost:${process.env.E2E_SIGNED_IN_PORT}`
// The printed link names localhost.
test.use({ baseURL: origin, person: 'nobody', trace: 'off', screenshot: 'off' })

/** Run the sign-in command of this run's own instance in a pseudo-terminal, and return the link it prints. */
async function signInLink(token: string | undefined): Promise<string> {
  const command = path.join(await verifyInstance(origin, token), 'run', 'sign-in')
  const output = await new Promise<string>((resolve, reject) => {
    execFile('script', ['-qec', command, '/dev/null'], { timeout: 30_000 }, (error, stdout) => {
      // The error of execFile, and the output, can hold the code.
      if (error) reject(new Error(`the sign-in command ended with ${String(error.code)}`))
      else resolve(stdout)
    })
  })
  const link = output.split(/\s+/).find((word) => word.startsWith(`${origin}/sign-in#code=`))
  if (!link) throw new Error('the sign-in command printed no link to this instance')
  return link
}

test('@active the sign-in command does not run for the instance of another run', async () => {
  await expect(signInLink('another-run-token-0000')).rejects.toThrow(ForeignInstanceError)
})

test('@active the first admin signs in with a one-time link, in every tab, and signs out of every tab', async ({ page, context, guard }) => {
  const link = await signInLink(process.env.E2E_RUN_TOKEN)
  // Not page.goto(): its step title and its errors show the address.
  await page.evaluate((address) => { window.location.href = address }, link)
  // Playwright logs every address that a page opens while it waits for a locator. So first wait here until the page has
  // removed the code from its address, and compare no address.
  await expect.poll(() => page.url() === `${origin}/sign-in`, { message: 'the code left the address' }).toBe(true)
  await expect(page.getByRole('heading', { name: 'Sign in as the first admin on this computer' })).toBeVisible()
  await expect(page.getByRole('checkbox', { name: 'Keep me signed in on this computer' })).toBeChecked()
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  const signedIn = { name: 'Signed in as e2e-admin, admin' }
  await expect(page.getByRole('group', signedIn)).toBeVisible()

  const second = await context.newPage()
  await attachGuard(second, guard)
  await second.goto('/users')
  await expect(second.getByRole('group', signedIn)).toBeVisible()
  await second.reload()
  await expect(second.getByRole('group', signedIn)).toBeVisible()
  await second.waitForLoadState('networkidle')

  // The other tab loads again without a session, and reads the status once before it knows that it has to sign in.
  guard.expectStatus('GET', /\/api\/v1\/status$/, 401)
  await page.getByRole('button', { name: 'Sign out options' }).click()
  await page.getByRole('menuitem', { name: 'Sign out', exact: true }).click()
  for (const tab of [page, second]) {
    await expect(tab.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
    await expect(tab.getByRole('group', signedIn)).toHaveCount(0)
  }
})
