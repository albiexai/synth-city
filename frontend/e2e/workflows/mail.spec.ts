import { withFailedRequest } from '../settings/support'
import { DIRECTOR_KEY, enterDirectorKey } from '../support/director-key'
import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active replies to a seeded Mail thread and handles a rejected reply', async ({ page, guard }) => {
  const actorKey = `e2e-release-review-${Date.now()}`
  const provision = await page.request.post('/api/v1/external/agent-mail/actors', {
    headers: { 'X-Synth-City-Operator-Token': DIRECTOR_KEY },
    data: { actor_key: actorKey, display_name: 'Release review fixture', kind: 'external_tool' },
  })
  expect(provision.ok()).toBe(true)
  const { token } = await provision.json() as { token: string }
  const subject = 'Review the release notes'
  const brief = 'Please check the migration entry before the review.'
  // Seed a thread owned by this test actor, addressed to the isolated Quiet team leader.
  const seeded = await page.request.post('/api/v1/external/agent-mail/messages', {
    headers: { Authorization: `Bearer ${token}` },
    data: { recipient_member_id: 9, subject, body_markdown: brief },
  })
  expect(seeded.ok()).toBe(true)
  const { message } = await seeded.json() as { message: { id: number } }
  const replies = new RegExp(`/api/v1/external/agent-mail/threads/${message.id}/replies$`)
  await page.addInitScript(({ key, token }) => {
    sessionStorage.setItem('albiex-synth-city-agent-mail-actor-key', key)
    sessionStorage.setItem('albiex-synth-city-agent-mail-actor-token', token)
  }, { key: actorKey, token })
  const failure = 'Could not send the release review reply'
  guard.expectStatus('POST', replies, 500)

  await atDesktopAndPhone(page, async viewport => {
    await page.goto('/agent-mail')
    if (viewport === 'desktop') await enterDirectorKey(page)
    await expect(page.getByRole('heading', { name: 'Agent Mail', exact: true })).toBeVisible()
    await page.getByRole('tab', { name: 'Conversations', exact: true }).click()
    const row = page.getByTestId('conversation-row').filter({ hasText: subject })
    await row.click()
    const thread = page.getByRole('dialog', { name: 'Agent Mail thread', exact: true })
    await expect(thread.getByText(brief, { exact: true })).toBeVisible()
    const reply = thread.getByRole('textbox', { name: 'Reply', exact: true })
    const send = thread.getByRole('button', { name: 'Send reply', exact: true })
    const draft = `I checked the release notes on ${viewport}.`
    const posted = thread.locator('p').filter({ hasText: draft })
    await reply.fill(draft)

    await withFailedRequest(page, 'POST', replies, failure, async () => {
      await send.click()
      await expect(page.getByText(failure, { exact: true })).toBeVisible()
      await expect(reply).toHaveValue(draft)
      await expect(posted).toHaveCount(0)
    })
    await send.click()
    await expect(reply).toHaveValue('')
    await expect(posted).toBeVisible()
    await thread.getByRole('button', { name: 'Close', exact: true }).last().click()
    await row.click()
    await expect(posted).toBeVisible()
  })
})
