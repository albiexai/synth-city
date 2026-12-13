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

    const homeBrowse = page.waitForResponse(response => {
      const url = new URL(response.url())
      return response.request().method() === 'GET' &&
        url.pathname === '/api/v1/projects/browse' && url.searchParams.get('path') === '~'
    })
    await page.getByRole('button', { name: 'Discover Projects', exact: true }).click()
    const homeResponse = await homeBrowse
    expect(homeResponse.ok()).toBe(true)
    const { path: home, directories } = await homeResponse.json() as { path: string; directories: string[] }
    expect(directories).toContain(name)
    const pathInput = page.getByPlaceholder('~/projects')
    await expect(pathInput).toHaveValue(home)
    const fixturePath = `${home.replace(/\/$/, '')}/${name}`
    await pathInput.fill(fixturePath)
    const search = page.getByRole('button', { name: 'Search', exact: true })
    await withFailedRequest(page, 'POST', discover, failure, async () => {
      await search.click()
      await expect(page.getByText(failure, { exact: true }).first()).toBeVisible()
    })
    const saved = page.getByRole('heading', { name, exact: true })
    await expect(saved).toHaveCount(0)

    const discovery = page.waitForResponse(response =>
      response.request().method() === 'POST' && discover.test(response.url()),
    )
    await search.click()
    const discoveryResponse = await discovery
    expect(discoveryResponse.request().postDataJSON()).toEqual({ base_path: fixturePath })
    expect(discoveryResponse.ok()).toBe(true)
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
