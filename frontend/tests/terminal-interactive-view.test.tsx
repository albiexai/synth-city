import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { TerminalView } from '@/features/cc-bridge/TerminalView'
import { ImageAttachmentDialog } from '@/features/cc-bridge/ImageAttachmentDialog'
import { clearOperatorToken, getOperatorToken, setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { ApiHttpError } from '@/lib/api'
import { clearUserSession, setUserSession } from '@/lib/authHeaders'
import { PermissionsProvider } from '@/features/auth/usePermissions'
import { refreshAuth, resetAuthState } from '@/features/auth/useSession'
import { fixtureFetch, jsonResponse } from './helpers/factory'

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

const terminal = vi.hoisted(() => ({
  attach: vi.fn(),
  detach: vi.fn(),
  focusTerminal: vi.fn(),
  setReadOnly: vi.fn(),
  readOnly: true,
}))
const attachments = vi.hoisted(() => ({ upload: vi.fn(), paste: vi.fn() }))

vi.mock('@/features/cc-bridge/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/features/cc-bridge/api')>()),
  uploadBridgeAttachment: attachments.upload,
  pasteBridgeAttachment: attachments.paste,
}))

vi.mock('@/features/cc-bridge/useTerminal', () => ({
  useTerminal: () => ({
    connected: false,
    ...terminal,
  }),
}))

beforeEach(() => {
  terminal.attach.mockReset().mockResolvedValue(undefined)
  terminal.detach.mockReset()
  terminal.focusTerminal.mockReset()
  terminal.setReadOnly.mockReset().mockResolvedValue(undefined)
  terminal.readOnly = true
  attachments.upload.mockReset().mockResolvedValue({ id: 9 })
  attachments.paste.mockReset().mockResolvedValue({ ok: true })
})
afterEach(() => {
  clearUserSession()
  vi.unstubAllGlobals()
})

/** A 401 as the backend answers it: the refusal code is the detail. */
const refused = (detail: string) => new ApiHttpError(detail, 401, undefined, undefined, undefined, detail)

describe('interactive terminal entry', () => { // invariant
  it('keeps terminal attachment read-only and refuses interaction without a prompt for members', async () => {
    fixtureFetch(path => jsonResponse(path === 'auth/status' ? { signin_enabled: true, device_flow_enabled: false }
      : { role: 'member', credential: 'session', directed_preset_ids: [1] }))
    setUserSession('synthetic-terminal-member')
    await refreshAuth()
    const view = render(<PermissionsProvider><TerminalView target="fixture:0.0" /></PermissionsProvider>)
    try {
      const interact = screen.getByRole('button', { name: 'Interactive' })
      expect(interact).toHaveAccessibleDescription('Only an admin can do this.')
      interact.focus()
      await userEvent.keyboard('{Enter}')
      fireEvent.click(interact)
      expect(terminal.attach).toHaveBeenCalledWith('fixture:0.0')
      expect(terminal.setReadOnly).not.toHaveBeenCalled()
      expect(screen.queryByRole('dialog')).toBeNull()
    } finally {
      view.unmount()
      resetAuthState()
    }
  })

  it('keeps delivery context locked read-only even with a stored operator credential', async () => {
    const user = userEvent.setup()
    setOperatorToken('test-stored')
    render(<TerminalView target="fixture:0.0" forceReadOnly />)
    const interactive = screen.getByRole('button', { name: 'Interactive' })
    expect(interactive).toBeDisabled()
    await user.click(interactive)
    expect(terminal.setReadOnly).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('keeps read-only access while asking for a masked Director key', async () => {
    const user = userEvent.setup()
    render(<TerminalView target="deck:0.0" />)

    await user.click(screen.getByRole('button', { name: 'Interactive' }))
    expect(screen.getByLabelText('Director key')).toHaveAttribute('type', 'password')
    expect(terminal.setReadOnly).not.toHaveBeenCalled()

    await user.type(screen.getByLabelText('Director key'), 'operator-secret')
    await user.click(screen.getByRole('button', { name: 'Enable interactive' }))
    await waitFor(() => expect(terminal.setReadOnly).toHaveBeenCalledWith(false, 'operator-secret'))
    expect(getOperatorToken()).toBe('operator-secret')
  })

  it('clears a rejected stored token and prompts for a replacement', async () => {
    const user = userEvent.setup()
    setOperatorToken('stale-secret')
    terminal.setReadOnly.mockRejectedValueOnce(refused('operator_token_invalid'))
    render(<TerminalView target="deck:0.0" />)

    await user.click(screen.getByRole('button', { name: 'Interactive' }))
    await waitFor(() => expect(getOperatorToken()).toBeNull())
    expect(screen.getByText(/Director key was rejected/i)).toBeInTheDocument()
    expect(screen.getByLabelText('Director key')).toHaveValue('')
  })
})

// #2089 (V1 review 1019): the stored key is stored or cleared only on an outcome of the key itself.
describe('the terminal keeps the key on outcomes that are not the key own', () => {
  it('a refused session keeps the stored key and opens no key prompt', async () => {
    const user = userEvent.setup()
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    terminal.setReadOnly.mockRejectedValueOnce(refused('user_session_invalid'))
    render(<TerminalView target="deck:0.0" />)
    await user.click(screen.getByRole('button', { name: 'Interactive' }))
    await waitFor(() => expect(terminal.setReadOnly).toHaveBeenCalledWith(false, undefined))
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
    expect(getOperatorToken()).toBe('stored-key')
    expect(screen.queryByLabelText('Director key')).not.toBeInTheDocument()
  })

  it('shows a session permission refusal without offering a Director key', async () => {
    const user = userEvent.setup()
    clearOperatorToken()
    setUserSession('sess-1')
    terminal.setReadOnly.mockRejectedValueOnce(new ApiHttpError('Not a Director of this team', 403))
    render(<TerminalView target="deck:0.0" />)
    await user.click(screen.getByRole('button', { name: 'Interactive' }))
    expect(terminal.setReadOnly).toHaveBeenCalledWith(false, undefined)
    expect(screen.queryByLabelText('Director key')).not.toBeInTheDocument()
  })

  it('requests an interactive ticket with a session alone and no key prompt', async () => {
    const user = userEvent.setup()
    clearOperatorToken()
    setUserSession('sess-1')
    render(<TerminalView target="deck:0.0" />)
    await user.click(screen.getByRole('button', { name: 'Interactive' }))
    expect(screen.queryByLabelText('Director key')).not.toBeInTheDocument()
    expect(terminal.setReadOnly).toHaveBeenCalledWith(false, undefined)
    expect(getOperatorToken()).toBeNull()
  })
})

it.each(['session', 'key'])('explains read-only image attachment with %s credentials', (mode) => {
  clearOperatorToken()
  if (mode === 'session') setUserSession('session-fixture')
  else setOperatorToken('key-fixture')
  try {
    const onSwitchInteractive = vi.fn()
    render(<ImageAttachmentDialog open fileName="fixture.png" fileSize={8} previewUrl="blob:fixture"
      targetLabel="fixture" uploading={false} pasting={false} readOnly error={null} attachment={null}
      onOpenChange={vi.fn()} onPaste={vi.fn()} onSwitchInteractive={onSwitchInteractive} />)
    const dialog = screen.getByRole('dialog', { name: 'Attach image to session' })
    expect(dialog).toHaveTextContent('requires interactive mode')
    expect(dialog).toHaveTextContent('This terminal is read-only.')
    if (mode === 'session') {
      expect(dialog).not.toHaveTextContent(/Director key/)
      expect(dialog).toHaveTextContent('Switch to interactive mode before pasting into tmux.')
    } else {
      expect(dialog).toHaveTextContent('interactive mode and the Synth City Director key')
      expect(dialog).toHaveTextContent('Enter the Synth City Director key to switch')
    }
    fireEvent.click(screen.getByRole('button', { name: 'Switch to interactive' }))
    expect(onSwitchInteractive).toHaveBeenCalledOnce()
  } finally {
    clearOperatorToken()
  }
})

describe('the attachment paste keeps the key unless the key itself was refused', () => {
  async function pasteWith(error: ApiHttpError) {
    terminal.readOnly = false
    attachments.paste.mockRejectedValueOnce(error)
    vi.stubGlobal('URL', Object.assign(Object.create(URL), { createObjectURL: () => 'blob:probe', revokeObjectURL: () => undefined }))
    const { container } = render(<TerminalView target="deck:0.0" />)
    const image = new File(['png'], 'shot.png', { type: 'image/png' })
    const wrapper = container.querySelector('[class*="flex-1"]') ?? container.firstElementChild!.children[0]
    await act(async () => { fireEvent.drop(wrapper, { dataTransfer: { files: [image], types: ['Files'] } }) })
    await waitFor(() => expect(attachments.upload).toHaveBeenCalled())
    await act(async () => { fireEvent.click(await screen.findByRole('button', { name: 'Paste reference' })) })
    await waitFor(() => expect(attachments.paste).toHaveBeenCalled())
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)) })
  }

  it('a refused terminal ticket keeps the stored key', async () => {
    setOperatorToken('stored-key')
    await pasteWith(refused('Invalid or expired token'))
    expect(getOperatorToken()).toBe('stored-key')
    expect(screen.queryByLabelText('Director key')).not.toBeInTheDocument()
  })

  it('a refused session keeps the stored key', async () => {
    setOperatorToken('stored-key')
    setUserSession('sess-1')
    await pasteWith(refused('user_session_invalid'))
    expect(getOperatorToken()).toBe('stored-key')
    expect(screen.queryByLabelText('Director key')).not.toBeInTheDocument()
  })

  it('with no session, a refused key is cleared and asked for again', async () => {
    setOperatorToken('stored-key')
    await pasteWith(refused('operator_token_invalid'))
    expect(getOperatorToken()).toBeNull()
    expect(await screen.findByLabelText('Director key')).toBeInTheDocument()
  })
})
