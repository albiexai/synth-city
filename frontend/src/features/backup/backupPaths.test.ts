import { afterEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '@/lib/api'

describe('backup request paths', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('joins a bare backup endpoint onto one /api/v1/ prefix', async () => {
    const fetchMock = vi.fn<(url: string) => Promise<Response>>(async () =>
      new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }),
    )
    vi.stubGlobal('fetch', fetchMock)
    await apiClient('backup/7/plan?project_path=%2Fsrv')
    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/backup/7/plan?project_path=%2Fsrv')
  })
})
