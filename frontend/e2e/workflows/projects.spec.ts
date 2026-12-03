import { withFailedRequest } from '../settings/support'
import { DIRECTOR_KEY } from '../support/director-key'
import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active discovers and tracks a seeded folder after a failed search', async ({ page, guard }) => {
  const discover = /\/api\/v1\/projects\/discover$/
  const failure = 'Could not discover the release folder'
  const name = 'release-playbook'
  const headers = { 'X-Synth-City-Operator-Token': DIRECTOR_KEY }
  guard.expectStatus('POST', discover, 500)
  await page.addInitScript(key => {
    sessionStorage.setItem('albiex-synth-city.agent-teams.operator-token', key)
  }, DIRECTOR_KEY)

  await atDesktopAndPhone(page, async () => {
    await page.goto('/projects')
    await expect(page).toHaveURL(url => url.pathname === '/harnesses/folders')
    await expect(page.getByRole('heading', { name: 'Folders Synth City knows about' })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'sample-app', exact: true })).toBeVisible()

    await page.getByRole('button', { name: 'Discover Projects', exact: true }).click()
    await page.getByPlaceholder('~/projects').fill(`~/${name}`)
    const search = page.getByRole('button', { name: 'Search', exact: true })
    await withFailedRequest(page, 'POST', discover, failure, async () => {
      await search.click()
      await expect(page.getByText(failure, { exact: true }).first()).toBeVisible()
    })
    const saved = page.getByRole('heading', { name, exact: true })
    await expect(saved).toHaveCount(0)

    await search.click()
    const discoveredName = page.getByText(name, { exact: true })
    await expect(discoveredName).toBeVisible()
    const resultRow = discoveredName.locator('xpath=ancestor::div[button][1]')
    const save = page.waitForResponse(response =>
      response.request().method() === 'POST' && /\/api\/v1\/projects$/.test(response.url()),
    )
    await resultRow.getByRole('button', { name: 'Add', exact: true }).click()
    const response = await save
    expect(response.ok()).toBe(true)
    const { id } = await response.json() as { id: number }
    try {
      await expect(saved).toBeVisible()
      await page.reload()
      await expect(saved).toBeVisible()
    } finally {
      const removed = await page.request.delete(`/api/v1/projects/${id}`, { headers })
      expect(removed.ok()).toBe(true)
    }
  })
})
