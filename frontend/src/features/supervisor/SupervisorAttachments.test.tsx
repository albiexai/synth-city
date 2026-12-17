import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { ApiHttpError } from '@/lib/api'
import { deleteSupervisorAttachment, listSupervisorAttachments, pasteSupervisorAttachment, uploadSupervisorAttachment } from './api'
import { SupervisorAttachments } from './SupervisorAttachments'

vi.mock('./api', () => ({
  listSupervisorAttachments: vi.fn(),
  uploadSupervisorAttachment: vi.fn(),
  pasteSupervisorAttachment: vi.fn(),
  deleteSupervisorAttachment: vi.fn(),
}))

const screenshot = { id: 8, original_filename: 'board.png', agent_path: 'private-path', prompt_text: 'private-prompt' }

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(listSupervisorAttachments).mockResolvedValue([])
  vi.mocked(uploadSupervisorAttachment).mockResolvedValue(screenshot)
  vi.mocked(pasteSupervisorAttachment).mockResolvedValue(undefined)
  vi.mocked(deleteSupervisorAttachment).mockResolvedValue(undefined)
})
afterEach(cleanup)

it('uploads to this session, lists by filename and deletes the chosen screenshot', async () => {
  const user = userEvent.setup()
  render(<SupervisorAttachments sessionId={21} writerId={null} pasteOpen={false} onPasteOpenChange={vi.fn()} />)
  await screen.findByText('No screenshots attached.')
  const file = new File(['fixture'], 'board.png', { type: 'image/png' })
  await user.upload(screen.getByLabelText('Add an image'), file)
  expect(await screen.findByText('board.png')).toBeInTheDocument()
  expect(uploadSupervisorAttachment).toHaveBeenCalledWith(21, file)
  expect(screen.queryByText(/private-path|private-prompt/)).toBeNull()
  await user.click(screen.getByRole('button', { name: 'Delete board.png' }))
  expect(await screen.findByText('No screenshots attached.')).toBeInTheDocument()
  expect(deleteSupervisorAttachment).toHaveBeenCalledWith(21, 8)
})

it.each([false, true])('pastes with the current writer and submit set to %s', async (submit) => {
  vi.mocked(listSupervisorAttachments).mockResolvedValue([screenshot])
  const user = userEvent.setup()
  const close = vi.fn()
  render(<SupervisorAttachments sessionId={21} writerId="current-writer" pasteOpen onPasteOpenChange={close} />)
  const dialog = await screen.findByRole('dialog', { name: 'Paste screenshot' })
  const paste = within(dialog).getByRole('button', { name: submit ? 'Paste and submit' : 'Paste' })
  await waitFor(() => expect(paste).toBeEnabled())
  await user.click(paste)
  expect(pasteSupervisorAttachment).toHaveBeenCalledWith(21, 8, 'current-writer', submit)
  await waitFor(() => expect(close).toHaveBeenCalledWith(false))
})

it('disables paste immediately when Type ends and shows the fixed busy text on refusal', async () => {
  vi.mocked(listSupervisorAttachments).mockResolvedValue([screenshot])
  vi.mocked(pasteSupervisorAttachment).mockRejectedValue(new ApiHttpError('raw-error', 409, undefined, 'supervisor_writer_busy'))
  const user = userEvent.setup()
  const onPasteOpenChange = vi.fn()
  const view = render(<SupervisorAttachments sessionId={21} writerId="writer" pasteOpen onPasteOpenChange={onPasteOpenChange} />)
  const dialog = await screen.findByRole('dialog', { name: 'Paste screenshot' })
  const paste = within(dialog).getByRole('button', { name: 'Paste' })
  await waitFor(() => expect(paste).toBeEnabled())
  await user.click(paste)
  expect(await within(dialog).findByText('Someone else is typing')).toBeInTheDocument()
  expect(within(dialog).queryByText('raw-error')).toBeNull()

  view.rerender(<SupervisorAttachments sessionId={21} writerId={null} pasteOpen onPasteOpenChange={onPasteOpenChange} />)
  expect(paste).toBeDisabled()
  await user.click(paste)
  expect(pasteSupervisorAttachment).toHaveBeenCalledTimes(1)
})
