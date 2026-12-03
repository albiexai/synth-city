import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active opens a seeded session transcript and reports a missing session', async ({ page, guard }) => {
  guard.expectStatus('GET', /\/api\/v1\/sessions\/[^/]+\/missing-release-session-(desktop|phone)\?/, 404)
  const nativeSessions = '/harnesses/claude-code/sessions'
  const assistantText = 'The release notes need a migration entry.'

  await atDesktopAndPhone(page, async viewport => {
    await page.goto('/sessions')
    await expect(page).toHaveURL(url => url.pathname === nativeSessions)
    await expect(page.getByRole('heading', { name: 'Session Transcripts' })).toBeVisible()
    await page.getByRole('link', { name: /Check the release notes\./ }).click()
    await expect(page).toHaveURL(/\/harnesses\/claude-code\/sessions\/[^/]+\/692ea03e-ebe5-44ff-86b3-31306a2ea18c$/)
    await expect(page.getByText(assistantText, { exact: true })).toBeVisible()

    const nativeDetail = new URL(page.url()).pathname
    const legacyDetail = nativeDetail.replace(nativeSessions, '/sessions')
    await page.goto(legacyDetail)
    await expect(page).toHaveURL(url => url.pathname === nativeDetail)
    await expect(page.getByText(assistantText, { exact: true })).toBeVisible()

    const missing = `missing-release-session-${viewport}`
    const missingResponse = page.waitForResponse(response => {
      const { pathname } = new URL(response.url())
      return response.request().method() === 'GET'
        && pathname.startsWith('/api/v1/sessions/') && pathname.endsWith(`/${missing}`)
    })
    await page.goto(`${nativeDetail.slice(0, nativeDetail.lastIndexOf('/'))}/${missing}`)
    await expect(page.getByText('Session not found', { exact: true })).toBeVisible()
    expect((await missingResponse).status()).toBe(404)
    await page.getByRole('button', { name: 'Back', exact: true }).click()
    await expect(page).toHaveURL(url => url.pathname === nativeSessions)
  })
})
