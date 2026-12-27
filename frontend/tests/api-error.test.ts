import { expect, it, vi } from 'vitest'
import { apiClient, ApiHttpError } from '../src/lib/api'

it('preserves a structured 409 message and block code, and explains why an active repo identity cannot change', async () => { // invariant
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
    detail: { message: 'Retry is blocked while a PR is preserved.', block_code: 'retry_blocked_preserved_pr' },
  }), { status: 409, headers: { 'Content-Type': 'application/json' } }))

  await expect(apiClient('/test')).rejects.toMatchObject({
    message: 'Retry is blocked while a PR is preserved.',
    status: 409,
    blockCode: 'retry_blocked_preserved_pr',
  } satisfies Partial<ApiHttpError>)
  fetchMock.mockRestore()

  const second = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
    detail: 'scope_identity_in_use',
  }), { status: 409, headers: { 'Content-Type': 'application/json' } }))

  await expect(apiClient('/test')).rejects.toThrow(/^This repo has active work\..*After a rename on GitHub, its new name is accepted while issues only wait/)
  second.mockRestore()
})

it('preserves and explains a structured team Director refusal', async () => { // invariant
  const detail = { code: 'last_team_director', team_ids: [4, 17] }
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json({ detail }, { status: 409 }))
  try {
    await expect(apiClient('users/3', { method: 'DELETE' })).rejects.toMatchObject({
      message: 'Each team must have at least one Director.',
      status: 409,
      code: 'last_team_director',
      detail,
    })
  } finally {
    fetchMock.mockRestore()
  }
})
