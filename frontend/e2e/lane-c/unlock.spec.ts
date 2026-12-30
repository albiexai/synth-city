import { createServer, request, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import type { Page } from '@playwright/test'
import { DIRECTOR_KEY, REFUSED_KEY_READS, submitKeyOnSignIn } from '../support/director-key'
import { expect, test } from '../support/guard'

// #515, #2665: the emergency key, entered on the sign-in page, opens Audit. A cancelled or refused key shows no event
// and no count, and forgetting the key takes the loaded events off the page (#659). Design reference: screen 16.

const KEY_STORAGE = 'albiex-synth-city.agent-teams.operator-token'
const EVENT_COUNT = /\b\d+\s+(audit\s+)?events?\b/i

const storedKey = (page: Page) => page.evaluate(key => window.sessionStorage.getItem(key), KEY_STORAGE)

/** The sign-in page that leads back to Audit. */
async function openSignIn(page: Page): Promise<void> {
  await page.goto('/sign-in?returnTo=%2Finsights%2Faudit')
  await expect(page.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
}

async function expectNoEvents(page: Page): Promise<void> {
  await expect(page.getByTestId('audit-feed-row')).toHaveCount(0)
  await expect(page.locator('main')).not.toContainText('Total audit events matching filters')
  await expect(page.locator('main')).not.toContainText(EVENT_COUNT)
}

test.describe('with no credential', () => {
  test.use({ person: 'nobody' })

  test('@active the emergency key entered on the sign-in page opens Audit with its events', async ({ page }) => {
    await openSignIn(page)
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await submitKeyOnSignIn(page)
    await expect(page).toHaveURL(url => url.pathname === '/insights/audit')
    await expect(page.getByRole('group', { name: 'Using the emergency key' })).toBeVisible()
    await expect(page.getByTestId('audit-feed-row').first()).toBeVisible()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await page.waitForLoadState('networkidle')
  })

  test('@active a cancelled key stays on the sign-in page, with no event and no count', async ({ page }) => {
    await openSignIn(page)
    await page.getByRole('button', { name: 'Use the emergency key' }).click()
    await page.getByRole('dialog').getByRole('button', { name: /cancel/i }).click()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(page).toHaveURL(url => url.pathname === '/sign-in')
    expect(await storedKey(page)).toBeNull()
    await expectNoEvents(page)
  })

  test('@active a wrong key is refused on the sign-in page, with no event and no count', async ({ page, guard }) => {
    guard.expectStatus('GET', REFUSED_KEY_READS, 401)
    await openSignIn(page)
    await submitKeyOnSignIn(page, 'wrong-director-key-0000000000000')
    await expect(page.getByRole('dialog')).toContainText('That key was rejected. Check it and try again.')
    await expect(page).toHaveURL(url => url.pathname === '/sign-in')
    expect(await storedKey(page)).toBeNull()
    await expectNoEvents(page)
  })

  test('@active Forget key takes the loaded events and counts off the page (#659)', async ({ page }) => {
    await openSignIn(page)
    await submitKeyOnSignIn(page)
    await expect(page.getByTestId('audit-feed-row').first()).toBeVisible()
    await expect(page.locator('main')).toContainText('Total audit events matching filters')

    await page.getByRole('button', { name: 'Forget key' }).click()
    await expect(page).toHaveURL(url => url.pathname === '/sign-in')
    expect(await storedKey(page)).toBeNull()
    await expectNoEvents(page)
    await page.waitForLoadState('networkidle')
  })
})

test.describe('with a stored key', () => {
  test.use({ person: 'key' })

  test('@active the events load on entry', async ({ page }) => {
    await page.goto('/insights/audit')
    await expect(page.getByRole('group', { name: 'Using the emergency key' })).toBeVisible()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(page.locator('main').getByText(/continuation|refused|request/i).first()).toBeVisible()
    await page.waitForLoadState('networkidle')
  })
})

/** A server on a free loopback port, and its origin. */
async function listen(server: Server): Promise<string> {
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`
}

// SI-D5 (#2672): a redirect off the controller's origin must not take the emergency key with it. Nothing here intercepts
// a request: Chromium does not send an intercepted redirect onward, so such a test would pass without the rule.
test('@active a redirect to another origin receives no credential', async ({ browser, baseURL }) => {
  const received: string[] = []
  // It accepts every origin and header, so only the browser's own rule keeps a request away.
  const other = createServer((incoming, outgoing) => {
    outgoing.writeHead(200, { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'content-type': 'application/json' })
    if (incoming.method !== 'OPTIONS') received.push(String(incoming.headers['x-synth-city-operator-token']))
    outgoing.end('{}')
  })
  const elsewhere = `${await listen(other)}/`
  // The controller's stand-in: it passes each request to the instance, and redirects the audit events elsewhere.
  let redirected = 0
  let allowed = 0
  // Host and port are the instance's alone: the request line of an incoming request gives only the path.
  const { hostname, port } = new URL(baseURL!)
  const front = createServer((incoming, outgoing) => {
    if (incoming.url!.startsWith('/api/v1/factory/audit-events')) {
      redirected += 1
      outgoing.writeHead(307, { location: elsewhere }).end()
      return
    }
    incoming.pipe(request({ hostname, port, path: incoming.url, method: incoming.method, headers: incoming.headers }, (answer) => {
      if (incoming.headers['x-synth-city-operator-token'] === DIRECTOR_KEY && answer.statusCode === 200) allowed += 1
      outgoing.writeHead(answer.statusCode!, answer.headers)
      answer.pipe(outgoing)
    }))
  })
  const origin = await listen(front)
  const context = await browser.newContext()
  try {
    // Only a page of the stand-in has a storage: about:blank refuses the property.
    await context.addInitScript(([name, key]) => { if (location.protocol === 'http:') sessionStorage.setItem(name, key) }, [KEY_STORAGE, DIRECTOR_KEY])
    const page = await context.newPage()
    await page.goto(`${origin}/insights/audit`)
    await expect.poll(() => allowed).toBeGreaterThan(0)  // The key does reach its own controller.
    await expect.poll(() => redirected).toBeGreaterThan(0)
    // Soft: when the redirect is followed, this text is missing and the next line shows what arrived.
    await expect.soft(page.getByText('Events are not shown. The read was refused or failed.')).toBeVisible()
    expect(received).toEqual([])
  } finally {
    await context.close()
    for (const server of [front, other]) {
      server.closeAllConnections()
      server.close()
    }
  }
})
