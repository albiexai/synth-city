import { execFileSync } from 'node:child_process'
import { expect, test } from '../support/guard'
import { watchEarlyReads } from '../support/person'
import { submitKeyOnSignIn, DIRECTOR_KEY } from '../support/director-key'

const OWNER = { 'X-Synth-City-Session-Token': 'e2e-seed-idle-agent' }
const LEADER = { 'X-Synth-City-Session-Token': 'e2e-mail-leader' }
const ITEM = 3
const NONCE = 'seed000000000003'

test('@active authenticated Mail plans, decisions, acknowledgements and reports use current sessions', async ({ request }) => {
  const proposed = await request.post('/api/v1/agent-mail/approval-requests', {
    headers: OWNER,
    data: { work_item_id: ITEM, dispatch_nonce: NONCE, summary: 'Check the isolated Mail flow.',
      plan_metadata: { paths: ['docs/import.md'] } },
  })
  expect(proposed.status()).toBe(200)
  const approval = await proposed.json()
  expect(approval.status).toBe('pending')
  expect(approval.owner_member_id).toBe(5)
  expect(approval.leader_member_id).toBe(1)
  const inbox = await request.get('/api/v1/agent-mail/agent/inbox?unread_only=false', { headers: LEADER })
  expect(inbox.status()).toBe(200)
  expect((await inbox.json()).messages.some((message: { id: number }) => message.id === approval.request_message_id)).toBe(true)
  const decision = await request.post('/api/v1/agent-mail/decisions', {
    headers: LEADER,
    data: { work_item_id: ITEM, dispatch_nonce: NONCE, approval_request_id: approval.id,
      decision: 'approved', reason: 'Approved for the isolated instance.' },
  })
  expect(decision.status()).toBe(200)
  const answer = await decision.json()
  expect(answer.sender_member_id).toBe(1)
  expect(answer.decision).toBe('approved')
  const thread = await request.get(`/api/v1/agent-mail/messages/${approval.request_message_id}/thread`, { headers: OWNER })
  expect(thread.status()).toBe(200)
  expect((await thread.json()).replies.some((message: { id: number }) => message.id === answer.id)).toBe(true)
  const acknowledged = await request.post(`/api/v1/agent-mail/messages/${answer.id}/ack`, { headers: OWNER })
  expect(acknowledged.status()).toBe(200)
  for (const status of ['ack_received', 'in_progress']) {
    const report = await request.post('/api/v1/agent-teams/dispatch-status', {
      headers: OWNER, data: { work_item_id: ITEM, status },
    })
    expect(report.status(), status).toBe(200)
    expect((await report.json()).dispatch_status).toBe('dispatched')
  }
})

test('@active Mail reads and actor creation require the correct credential', async ({ request }) => {
  const invalidCredentials: Record<string, string>[] = [{}, { 'X-Synth-City-Operator-Token': 'wrong-key' },
    { 'X-Synth-City-Session-Token': 'wrong-session' }]
  for (const headers of invalidCredentials) {
    const read = await request.get('/api/v1/agent-mail/messages', { headers })
    expect(read.status()).toBe(401)
  }
  const read = await request.get('/api/v1/agent-mail/messages', { headers: { 'X-Synth-City-Operator-Token': DIRECTOR_KEY } })
  expect(read.status()).toBe(200)
  const actor = await request.post('/api/v1/external/agent-mail/actors', {
    headers: { 'X-Synth-City-Operator-Token': DIRECTOR_KEY },
    data: { actor_key: 'e2e-mail-auth-flow', display_name: 'Mail flow actor' },
  })
  expect(actor.status()).toBe(200)
  const credential = await actor.json()
  const me = await request.get('/api/v1/external/agent-mail/actors/me', {
    headers: { Authorization: `Bearer ${credential.token}` },
  })
  expect(me.status()).toBe(200)
  expect((await me.json()).actor_key).toBe('e2e-mail-auth-flow')
})

test.describe('a person with the emergency key', () => {
  test.use({ person: 'nobody' })

  test('@active signs in on the sign-in page, reads Agent Mail and writes with the key', async ({ page, request, guard }) => {
    const leaves = watchEarlyReads(page)
    const displayName = 'Emergency key journey actor'
    const seeded = await request.post('/api/v1/external/agent-mail/actors', {
      headers: { 'X-Synth-City-Operator-Token': DIRECTOR_KEY },
      data: { actor_key: `e2e-key-write-${Date.now()}`, display_name: displayName },
    })
    expect(seeded.ok()).toBe(true)
    const reads: string[] = []
    page.on('request', request => {
      if (/\/api\/v1\/agent-mail\/(team|messages)/.test(request.url())) reads.push(request.url())
    })
    await page.goto('/sign-in?returnTo=%2Fagent-mail')
    await expect(page.getByRole('heading', { name: 'Sign in to Albiex Synth City' })).toBeVisible()
    expect(reads).toEqual([])
    await submitKeyOnSignIn(page)
    await expect(page.getByRole('tab', { name: 'Team', exact: true })).toBeVisible()
    await expect.poll(() => reads.length).toBeGreaterThan(0)

    // The first reads go out without the key and are repeated with it. Let that finish before the page is left.
    await page.waitForLoadState('networkidle')
    await page.goto('/agent-mail/external-actors')
    const row = page.getByRole('listitem').filter({ has: page.getByRole('heading', { name: displayName }) }).last()
    await row.getByRole('button', { name: `Revoke ${displayName}` }).click()
    const revoked = page.waitForResponse(response =>
      response.request().method() !== 'GET' && /\/external\/agent-mail\/actors\/\d+/.test(response.url()))
    await page.getByRole('alertdialog').getByRole('button', { name: 'Revoke', exact: true }).click()
    const answer = await revoked
    expect(answer.ok()).toBe(true)
    expect(answer.request().headers()['x-synth-city-operator-token']).toBe(DIRECTOR_KEY)
    expect(answer.request().headers()['x-synth-city-user-session']).toBeUndefined()
    await expect(row.getByText('Revoked', { exact: true })).toBeVisible()
    await page.waitForLoadState('networkidle')
    await leaves(guard, [])
  })

  test('@active the sign-in page asks for the key only when the person chooses, also while the status is delayed', async ({ page, guard }) => {
    const leaves = watchEarlyReads(page)
    const dialog = page.getByRole('dialog', { name: /Director key/i })
    await page.route('**/api/v1/auth/status', async route => {
      await new Promise<void>(resolve => { setTimeout(resolve, 2000) })
      await route.continue()
    })
    await page.goto('/sign-in?returnTo=%2Fagent-mail')
    const choose = page.getByRole('button', { name: 'Use the emergency key' })
    await expect(choose).toBeDisabled()
    await expect(dialog).toBeHidden()
    await expect(choose).toBeEnabled()
    await expect(dialog).toBeHidden()
    await submitKeyOnSignIn(page)
    await expect(page.getByRole('tab', { name: 'Team', exact: true })).toBeVisible()
    await page.waitForLoadState('networkidle')
    await leaves(guard, [])
  })
})

test('@active native content hooks keep a fixed reminder without Mail credentials', async ({ request, baseURL }) => {
  for (const [path, event] of [['session-start', 'SessionStart'], ['user-prompt-submit', 'UserPromptSubmit']]) {
    const output = execFileSync('/usr/bin/curl', ['-s', '-f', '--connect-timeout', '0.25', '-m', '1',
      '-X', 'POST', `${baseURL}/api/v1/agent-mail/hooks/${path}`,
      '-H', 'Content-Type: application/json', '--data-binary', '@-'], {
      input: JSON.stringify({ session_id: 'e2e-native-hook', cwd: '/synthetic' }), encoding: 'utf8',
    })
    expect(JSON.parse(output)).toEqual({ hookSpecificOutput: {
      hookEventName: event, additionalContext: 'Check your Albiex Synth City inbox.',
    } })
  }
  const context = await request.post('/api/v1/agent-mail/hooks/session-start', {
    headers: OWNER, data: { session_id: 'e2e-native-hook', cwd: '/synthetic', team_slot_id: 1 },
  })
  expect(context.status()).toBe(200)
  // With sign-in required, a hook trusts only the calling process in a pane: a token alone gets the fixed reminder.
  expect(await context.json()).toEqual({ hookSpecificOutput: {
    hookEventName: 'SessionStart', additionalContext: 'Check your Albiex Synth City inbox.',
  } })
  for (const path of ['session-end', 'post-tool-use']) {
    const response = await request.post(`/api/v1/agent-mail/hooks/${path}`, { data: {} })
    expect(response.status()).toBe(200)
    expect(await response.json()).toEqual({})
  }
})
