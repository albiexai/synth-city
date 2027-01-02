import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { HASH, PREVIEW, PROPOSAL, PROPOSAL_ID, REPLACEMENT, SETUP_DONE, SETUP_ID } from '../../../tests/fixtures/setup-proposal'
import { SetupProposals } from './SetupProposals'

const ROOT = 'factory/setup-proposals'
type Call = { method: string; path: string; body: unknown }
const json = (body: unknown, status = 200) => Response.json(body, { status })

function serve(handler: (call: Call) => Response | undefined | Promise<Response> = () => undefined) {
  const calls: Call[] = []
  const world = { proposals: [PROPOSAL] }
  vi.stubGlobal('fetch', vi.fn(async (resource: string, options?: RequestInit) => {
    const call = { method: options?.method ?? 'GET', path: new URL(resource, 'http://localhost').pathname.replace(/^\/api\/v1\//, ''),
      body: typeof options?.body === 'string' ? JSON.parse(options.body) : undefined }
    calls.push(call)
    const result = handler(call)
    if (result !== undefined) return result
    if (call.path === ROOT && call.method === 'GET') return json(world.proposals)
    if (call.path === `${ROOT}/${PROPOSAL_ID}/preview`) return json(PREVIEW)
    if (call.path === `${ROOT}/${PROPOSAL_ID}/approve`) return json({ setup_id: SETUP_ID, status: 'running' }, 202)
    if (call.path === `factory/setups/${SETUP_ID}`) return json(SETUP_DONE)
    if (call.path === `${ROOT}/${PROPOSAL_ID}/decline`) return json({ proposal_id: PROPOSAL_ID, status: 'declined' })
    return json({ detail: 'setup_proposal_not_found' }, 404)
  }))
  return { calls, world, writes: () => calls.filter(({ method, path }) => method === 'POST' && /\/(approve|decline)$/.test(path)) }
}

function show() {
  const actor = userEvent.setup()
  render(<MemoryRouter><SetupProposals /></MemoryRouter>)
  return actor
}
async function open(actor: ReturnType<typeof userEvent.setup>) {
  await actor.click(await screen.findByRole('button', { name: 'Review Example/Project' }))
  const dialog = await screen.findByRole('dialog', { name: 'Review setup proposal' })
  await within(dialog).findByText(HASH)
  return dialog
}
async function confirm(actor: ReturnType<typeof userEvent.setup>, dialog: HTMLElement) {
  await actor.click(within(dialog).getByRole('button', { name: 'Approve' }))
  await actor.click(within(dialog).getByRole('button', { name: 'Confirm approval' }))
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it('keeps the original proposal and full plan hash when refresh brings a replacement', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const { world, writes } = serve()
  const actor = show()
  const dialog = await open(actor)
  world.proposals = [REPLACEMENT]
  await act(async () => vi.advanceTimersByTimeAsync(31_000))
  expect(await within(dialog).findByText(/proposal was replaced/i)).toBeInTheDocument()
  expect(within(dialog).getByText(HASH)).toBeInTheDocument()
  expect(within(dialog).queryByText('New project')).toBeNull()
  expect(within(dialog).getByRole('button', { name: 'Approve' })).toBeDisabled()
  expect(writes()).toHaveLength(0)
})

it('requires confirmation and sends only the displayed proposal ID and full hash', async () => {
  const { writes } = serve()
  const actor = show()
  const dialog = await open(actor)
  await actor.click(within(dialog).getByRole('button', { name: 'Approve' }))
  expect(writes()).toHaveLength(0)
  expect(within(dialog).getByText(HASH)).toBeInTheDocument()
  await actor.click(within(dialog).getByRole('button', { name: 'Confirm approval' }))
  expect(await within(dialog).findByText('Setup completed')).toBeInTheDocument()
  expect(writes()).toEqual([{ method: 'POST', path: `${ROOT}/${PROPOSAL_ID}/approve`, body: { plan_hash: HASH } }])
  expect(within(dialog).getByRole('link', { name: 'Review agent launch in Teams' })).toHaveAttribute('href', '/teams/8')
})

it.each(['setup_proposal_not_found', 'setup_plan_changed'])('shows a refused decision (%s) and does not send it again', async code => {
  const { writes } = serve(call => call.path.endsWith('/approve') ? json({ detail: code }, code === 'setup_proposal_not_found' ? 404 : 409) : undefined)
  const actor = show()
  const dialog = await open(actor)
  await confirm(actor, dialog)
  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    code === 'setup_proposal_not_found' ? /expired|replaced/i : /plan changed/i,
  )
  expect(within(dialog).queryByRole('button', { name: 'Confirm approval' })).toBeNull()
  expect(writes()).toHaveLength(1)
})

it('reads the original ID again after an unclear answer and never repeats approval', async () => {
  let reads = 0
  const { calls, writes } = serve(call => {
    if (call.path.endsWith('/approve')) throw new TypeError('Network interrupted')
    if (call.path === `${ROOT}/${PROPOSAL_ID}` && call.method === 'GET') {
      reads += 1
      return json({ proposal_id: PROPOSAL_ID, status: reads === 1 ? 'open' : 'accepted', setup_id: reads === 1 ? null : SETUP_ID })
    }
  })
  const actor = show()
  const dialog = await open(actor)
  await confirm(actor, dialog)
  const again = await within(dialog).findByRole('button', { name: 'Check result again' })
  expect(writes()).toHaveLength(1)
  await actor.click(again)
  expect(await within(dialog).findByText('Setup completed')).toBeInTheDocument()
  expect(calls.filter(call => call.method === 'GET' && call.path === `${ROOT}/${PROPOSAL_ID}`)).toHaveLength(2)
  expect(writes()).toHaveLength(1)
})

it('declines the open proposal without approving or starting a setup', async () => {
  const { writes } = serve()
  const actor = show()
  const dialog = await open(actor)
  await actor.click(within(dialog).getByRole('button', { name: 'Decline' }))
  expect(await within(dialog).findByText('Proposal declined')).toBeInTheDocument()
  expect(writes()).toEqual([{ method: 'POST', path: `${ROOT}/${PROPOSAL_ID}/decline`, body: undefined }])
})

it('does not offer approval after the local expiry interval', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  const { world, writes } = serve()
  world.proposals = [{ ...PROPOSAL, expires_in_seconds: 1 }]
  const actor = show()
  const dialog = await open(actor)
  await act(async () => vi.advanceTimersByTimeAsync(1100))
  await waitFor(() => expect(within(dialog).getByText(/proposal expired/i)).toBeInTheDocument())
  expect(within(dialog).getByRole('button', { name: 'Approve' })).toBeDisabled()
  expect(writes()).toHaveLength(0)
})


it('retains a read-only decision after an unclear decline and removal from the list', async () => {
  const { calls, world, writes } = serve(call => {
    if (call.path.endsWith('/decline')) {
      world.proposals = []
      throw new TypeError('Network interrupted')
    }
  })
  const actor = show()
  const dialog = await open(actor)
  await actor.click(within(dialog).getByRole('button', { name: 'Decline' }))
  await within(dialog).findByRole('button', { name: 'Check result again' })
  await actor.click(within(dialog).getByRole('button', { name: 'Close' }))
  await actor.click(await screen.findByRole('button', { name: 'Check decision for Example/Project' }))
  const reopened = await screen.findByRole('dialog')
  expect(within(reopened).getByText(HASH, { exact: false })).toBeInTheDocument()
  expect(within(reopened).queryByRole('button', { name: 'Decline' })).toBeNull()
  await actor.click(within(reopened).getByRole('button', { name: 'Check result again' }))
  expect(await within(reopened).findByRole('alert')).toHaveTextContent(/unconfirmed/i)
  expect(calls.filter(call => call.method === 'GET' && call.path === `${ROOT}/${PROPOSAL_ID}`)).toHaveLength(2)
  expect(writes()).toHaveLength(1)
})


it('shows readable harness names and the server ready remedy', async () => {
  const labels = {
    'harness.binary': 'Harness installation',
    'harness.login': 'Harness sign-in',
    'harness.agent_mail': 'Harness Agent Mail',
    'harness.codex_login_expiry': 'Codex access token expiry',
  }
  const preview = { ...PREVIEW, checks: {
    ...PREVIEW.checks, ...Object.fromEntries(Object.keys(labels).map(key => [key, {
      status: 'ready', code: 'fixture_ready', remedy: 'No action required.',
    }]))
  } }
  const { writes } = serve(call => call.path === `${ROOT}/${PROPOSAL_ID}/preview` ? json(preview) : undefined)
  const dialog = await open(show())
  const section = within(dialog).getByRole('region', { name: 'Preflight checks' })
  for (const label of Object.values(labels)) {
    expect(within(section).getByText(new RegExp(`${label}:`))).toHaveTextContent('ready. No action required.')
  }
  expect(section).not.toHaveTextContent('harness.codex login expiry')
  expect(writes()).toHaveLength(0)
})

it.each([false, true])('displays the exact original plan and approves its hash (clone=%s)', async (clone) => {
  const plan = {
    ...PREVIEW.plan,
    checkout: { ...PREVIEW.plan.checkout, clone, existing: clone ? null : PREVIEW.plan.checkout.existing },
    computer_changes: [{ kind: 'folder_trust', path: '/home/factory/"plan": {inodes} \\ quoted' }],
  }
  const exactIntegers = (text: string) => text.replace(/"inode":( *)2\b/, (_match, spaces) => `"inode":${spaces}9007199254740993`)
    .replace(/"inode":( *)3\b/, (_match, spaces) => `"inode":${spaces}18446744073709551615`)
  const raw = exactIntegers(JSON.stringify({ ...PREVIEW, plan })).replace('"plan":', '"pl\\u0061n":')
  const expected = exactIntegers(JSON.stringify(plan, null, 2))
  const { writes } = serve(call => call.path === `${ROOT}/${PROPOSAL_ID}/preview`
    ? new Response(raw, { headers: { 'Content-Type': 'application/json' } }) : undefined)
  const actor = show()
  const dialog = await open(actor)
  expect(dialog.querySelector('pre')?.textContent).toBe(expected)
  await confirm(actor, dialog)
  expect(writes()).toEqual([{ method: 'POST', path: `${ROOT}/${PROPOSAL_ID}/approve`, body: { plan_hash: HASH } }])
})

it('prevents approval when the preview has no complete plan', async () => {
  const { writes } = serve(call => call.path === `${ROOT}/${PROPOSAL_ID}/preview`
    ? json({ ...PREVIEW, plan: null, extra: { plan: PREVIEW.plan } }) : undefined)
  const actor = show()
  await actor.click(await screen.findByRole('button', { name: 'Review Example/Project' }))
  const dialog = await screen.findByRole('dialog', { name: 'Review setup proposal' })
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('The complete setup plan could not be read.')
  expect(dialog.querySelector('pre')).toBeNull()
  expect(within(dialog).getByRole('button', { name: 'Approve' })).toBeDisabled()
  expect(writes()).toHaveLength(0)
})
