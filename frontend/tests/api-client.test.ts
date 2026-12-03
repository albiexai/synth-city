import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, ApiHttpError, onApiWrite } from '../src/lib/api'

describe('ApiClient', () => {
  afterEach(() => vi.restoreAllMocks())

  it('returns an empty object for HTTP 204 and reports one write, as apiClient does', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(null, { status: 204 }))
    const written = vi.fn()
    const stop = onApiWrite(written)
    try {
      await expect(api.delete('/test')).resolves.toEqual({})
      expect(written).toHaveBeenCalledTimes(1)
    } finally {
      stop()
    }
  })

  it('maps an operator error, throws it as ApiHttpError and reports no write', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'operator_token_invalid' }), {
      status: 401, headers: { 'Content-Type': 'application/json' },
    }))
    const written = vi.fn()
    const stop = onApiWrite(written)
    try {
      await expect(api.post('/test', {})).rejects.toMatchObject({
        message: 'The Director key was rejected. Clear it and enter a valid key.',
        status: 401,
      } satisfies Partial<ApiHttpError>)
      expect(written).not.toHaveBeenCalled()
    } finally {
      stop()
    }
  })
})
