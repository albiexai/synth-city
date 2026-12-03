import type { Locator, Page, Response } from '@playwright/test'
import { DIRECTOR_KEY, enterDirectorKey } from '../support/director-key'
import { expect } from '../support/guard'

const viewports = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'phone', width: 390, height: 844 },
] as const

export const spawnEndpoint = /\/api\/v1\/agent-bridge\/sessions(?:\?|$)/
const sessionsPath = '/api/v1/agent-bridge/sessions'

export async function atDesktopAndPhone(
  page: Page,
  exercise: (viewport: (typeof viewports)[number]['name']) => Promise<void>,
) {
  for (const { name, width, height } of viewports) {
    await page.setViewportSize({ width, height })
    await exercise(name)
  }
}

export async function openLaunchDialog(page: Page, path: string) {
  await page.goto(path)
  await expect(page.getByRole('heading', { name: 'Live sessions', exact: true })).toBeVisible()
  await expect(page.getByText('Sessions (8)', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'New session', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'New session', exact: true })
  await dialog.getByRole('combobox', { name: 'Folder' }).click()
  await page.getByRole('option', { name: /sample-app/ }).first().click()
  return dialog
}

export async function submitLaunch(page: Page, dialog: Locator): Promise<Response> {
  const response = page.waitForResponse(candidate =>
    candidate.request().method() === 'POST' && spawnEndpoint.test(candidate.url()),
  )
  await dialog.getByRole('button', { name: 'Start session', exact: true }).click()
  const prompt = page.getByRole('dialog', { name: /Director key/i })
  const needsKey = await Promise.race([
    response.then(() => false),
    prompt.waitFor({ state: 'visible' }).then(() => true),
  ])
  if (needsKey) await enterDirectorKey(page)
  return response
}

export async function inspectLaunchedSession(
  page: Page,
  dialog: Locator,
  launch: Response,
  inspect: (sessionName: string) => Promise<void>,
) {
  expect(launch.ok()).toBe(true)
  const { session_name: sessionName } = await launch.json() as { session_name: string }
  try {
    await expect(dialog).toBeHidden()
    await inspect(sessionName)
  } finally {
    // Only terminate the standalone session returned by this isolated launch.
    const headers = { 'X-Synth-City-Operator-Token': DIRECTOR_KEY }
    const removed = await page.request.delete(`${sessionsPath}/${encodeURIComponent(sessionName)}`, { headers })
    expect(removed.ok()).toBe(true)
    expect((await removed.json()).killed).toBe(true)
  }
}
