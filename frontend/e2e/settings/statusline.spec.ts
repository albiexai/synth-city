import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active saves status line padding and reports a rejected save', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/statusline$/
  const writeError = 'Could not write status line settings'
  guard.expectStatus('PUT', endpoint, 500)

  await atDesktopAndPhone(page, 'statusline', async viewport => {
    await expect(page.getByRole('heading', { name: 'Status Line', exact: true })).toBeVisible()
    await expect(page.getByText(/Using script: .*\/project-status\.sh/)).toBeVisible()
    const padding = page.getByRole('spinbutton', { name: 'Padding' })
    const save = page.getByRole('button', { name: 'Save Configuration' })
    const before = viewport === 'desktop' ? '1' : '2'
    const after = viewport === 'desktop' ? '2' : '4'

    await expect(padding).toHaveValue(before)
    await padding.fill(after)
    await save.click()
    await expect(page.getByText(`Padding: ${after}`, { exact: true })).toBeVisible()
    await page.reload()
    await expect(padding).toHaveValue(after)

    // Inject a failed write only for the rejected value. Successful saves use the real backend.
    await page.route(endpoint, route => {
      const request = route.request()
      if (request.method() !== 'PUT' || request.postDataJSON().padding !== 9) return route.fallback()
      return route.fulfill({ status: 500, json: { detail: writeError } })
    })
    await padding.fill('9')
    await save.click()
    await expect(page.getByText(writeError, { exact: true })).toBeVisible()
    await page.unroute(endpoint)
    await page.reload()
    await expect(padding).toHaveValue(after)
  })
})
