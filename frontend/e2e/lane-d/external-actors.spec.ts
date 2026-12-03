import { DIRECTOR_KEY, enterDirectorKey } from '../support/director-key'
import { expect, test } from '../support/guard'

test('@active an external actor credential can be revoked and a rejected change is visible', async ({ page, request, guard }) => {
  const actors = '/api/v1/external/agent-mail/actors'
  const displayName = 'Credential journey actor'
  const seeded = await request.post(actors, {
    headers: { 'X-Synth-City-Operator-Token': DIRECTOR_KEY },
    data: { actor_key: 'e2e-credential-journey', display_name: displayName },
  })
  expect(seeded.ok()).toBe(true)
  const { actor } = await seeded.json() as { actor: { id: number } }

  const rotate = new RegExp(`${actors}/${actor.id}/rotate$`)
  guard.expectStatus('POST', rotate, 503)
  await page.route(rotate, route => route.fulfill({ status: 503, json: { detail: 'external_actor_busy' } }))

  await page.goto('/agent-mail/external-actors')
  await expect(page.getByRole('heading', { name: 'External actors' })).toBeVisible()
  await page.getByRole('button', { name: 'Load external actors' }).click()
  await enterDirectorKey(page)
  const row = page.getByRole('listitem').filter({ has: page.getByRole('heading', { name: displayName }) })
  await expect(row.getByText('Active', { exact: true })).toBeVisible()

  await row.getByRole('button', { name: `Rotate ${displayName}` }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Rotate', exact: true }).click()
  await expect(page.getByRole('alert')).toHaveText('Could not confirm the credential change. Refresh the list before trying again.')
  await expect(row.getByText('Active', { exact: true })).toBeVisible()

  await page.getByRole('button', { name: 'Refresh' }).click()
  await row.getByRole('button', { name: `Revoke ${displayName}` }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Revoke', exact: true }).click()
  await expect(row.getByText('Revoked', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Refresh' }).click()
  await expect(row.getByText('Revoked', { exact: true })).toBeVisible()
})
