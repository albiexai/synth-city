import { expect, test } from '../support/guard'
import { atDesktopAndPhone, withFailedRequest } from './support'

test('@active opens a seeded session context and handles a failed refresh', async ({ page, guard }) => {
  const endpoint = /\/api\/v1\/context\/active(?:\?|$)/
  guard.expectStatus('GET', endpoint, 500)

  await atDesktopAndPhone(page, 'context', async () => {
    await expect(page.getByRole('heading', { name: 'Context Window' })).toBeVisible()
    const session = page.getByRole('button', { name: /692ea03e/ })
    const analysis = page.getByRole('heading', { name: 'Context Composition' })
    const refresh = page.getByRole('button', { name: 'Refresh', exact: true })

    await session.click()
    await expect(analysis).toBeVisible()
    await withFailedRequest(page, 'GET', endpoint, 'Could not read the session list', async () => {
      await refresh.click()
      await expect(page.getByRole('alert')).toContainText('Could not read active sessions.')
      await expect(analysis).toHaveCount(0)
    })
    await refresh.click()
    await session.click()
    await expect(analysis).toBeVisible()
  })
})
