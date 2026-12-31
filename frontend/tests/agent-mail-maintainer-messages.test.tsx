import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MaintainerMessagesTab } from '@/features/agent-mail/MaintainerMessagesTab'
import { fetchMaintainerMessages } from '@/features/agent-mail/api'

vi.mock('@/features/agent-mail/api', () => ({ fetchMaintainerMessages: vi.fn() }))
afterEach(() => { cleanup(); vi.resetAllMocks() })

describe('Maintainer message history', () => {
  it('renders the body as plain text and requests only older history', async () => {
    const literal = '<img src=x onerror=alert(1)>'
    vi.mocked(fetchMaintainerMessages)
      .mockResolvedValueOnce({ messages: [{
        id: 8, team_id: 1, team_name: 'Alpha', maintainer_name: 'Maintenance',
        direction: 'to_maintainer', text: literal, created_at: '2026-12-31T02:00:00Z',
        read_at: null, urgent: true,
      }], next_before: 8 })
      .mockResolvedValueOnce({ messages: [], next_before: null })
    const { container } = render(<MaintainerMessagesTab />)
    expect(await screen.findByText(literal)).toBeInTheDocument()
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText('Supervisor → Maintenance')).toBeInTheDocument()
    expect(screen.getByText('Unread')).toBeInTheDocument()
    expect(screen.getByText('Urgent')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Older messages' }))
    expect(await screen.findByText('No maintainer messages.')).toBeInTheDocument()
    expect(fetchMaintainerMessages).toHaveBeenLastCalledWith(8, expect.any(AbortSignal))
    expect(screen.queryByRole('button', { name: /send|mark as read/i })).not.toBeInTheDocument()
  })

  it('shows a refused or failed read and can refresh', async () => {
    vi.mocked(fetchMaintainerMessages).mockRejectedValueOnce(new Error('Read refused'))
      .mockResolvedValueOnce({ messages: [], next_before: null })
    render(<MaintainerMessagesTab />)
    expect(await screen.findByRole('alert')).toHaveTextContent('Read refused')
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(await screen.findByText('No maintainer messages.')).toBeInTheDocument()
  })
})
