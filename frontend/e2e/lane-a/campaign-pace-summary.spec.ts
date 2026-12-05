import { DIRECTOR_KEY } from '../support/director-key'
import { expect, test } from '../support/guard'

const campaignId = 2901
const campaign = `/insights/retrospectives/${campaignId}`
const director = { 'X-Synth-City-Operator-Token': DIRECTOR_KEY }
const supervisor = { Authorization: 'Bearer e2e-supervisor-token' }
const inbox = '/api/v1/external/agent-mail/supervisor-inbox'

test('@active a frozen campaign shows the Supervisor’s checked pace summary at 390 px', async ({ page, request }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(campaign)
  const card = page.getByRole('region', { name: 'Pace at a glance' })
  await expect(card).toContainText('No pace summary was requested for this campaign.')

  const created = await request.post(`/api/v1/agent-teams/campaigns/${campaignId}/pace-summary`, { headers: director })
  expect(created.status()).toBe(201)
  await page.reload()
  await expect(card).toContainText('Waiting for the Supervisor’s summary.')

  const mail = await request.get(inbox, { headers: supervisor })
  expect(mail.ok()).toBeTruthy()
  const messages = await mail.json() as { id: number; body_markdown: string; payload?: { kind?: string; campaign_id?: number } }[]
  const root = messages.find(message => message.payload?.kind === 'campaign_pace_summary' && message.payload.campaign_id === campaignId)
  expect(root?.body_markdown).toContain('`flow.queued.median_seconds` = 542 seconds (partial, n=5)')
  if (!root) throw new Error('The Supervisor inbox did not receive the pace request')

  const submit = (value: string) => request.post(`/api/v1/external/agent-mail/campaign-summaries/${root.id}`, {
    headers: supervisor,
    data: { snapshot_version: 1, findings: [{
      title: 'The queue shaped this campaign',
      figures: [{ path: 'flow.queued.median_seconds', value, unit: 'minutes' }],
      reading: 'The **recorded queue** had partial coverage.',
      links: ['#campaign-flow'],
    }] },
  })
  const refused = await submit('9.00')
  expect(refused.status()).toBe(422)
  expect(await refused.json()).toMatchObject({
    detail: { code: 'campaign_summary_figure_mismatch', figures: [{ path: 'flow.queued.median_seconds', recorded: 542 }] },
  })
  await page.reload()
  await expect(card).toContainText('Waiting for the Supervisor’s summary.')
  const accepted = await submit('9.0')
  expect(accepted.status()).toBe(200)
  await page.reload()
  await expect(card).toContainText('Judgement')
  await expect(card).toContainText('Supervisor (e2e)')
  await expect(card).toContainText('9.0 min · partial · n = 5')
  await expect(card.locator('strong')).toHaveText('recorded queue')
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)

  await card.getByRole('link', { name: 'Pinned to snapshot version 1' }).click()
  await expect(page.getByRole('heading', { name: 'Pinned campaign snapshot' })).toBeVisible()
  await expect(card).toContainText('The queue shaped this campaign')
})
