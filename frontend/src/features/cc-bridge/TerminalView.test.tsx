import { act, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { TerminalView } from './TerminalView'

const detach = vi.fn()
const attach = vi.fn(() => Promise.resolve())
const wire = vi.hoisted(() => ({
  ticket: vi.fn(),
  data: vi.fn(),
  send: vi.fn(),
}))

vi.mock('./api', async (importOriginal) => ({
  ...await importOriginal<typeof import('./api')>(),
  fetchTerminalToken: wire.ticket,
}))
vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    loadAddon() {}
    open() {}
    attachCustomKeyEventHandler() {}
    clear() {}
    dispose() {}
    onData = wire.data
    onResize = () => ({ dispose: () => {} })
  },
}))
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { fit() {} } }))

class FixtureSocket extends EventTarget {
  static OPEN = 1
  readyState = FixtureSocket.OPEN
  send = wire.send
  close() {
    this.dispatchEvent(new Event('close'))
  }
}

vi.mock('./useTerminal', () => ({
  useTerminal: () => ({
    connected: true,
    readOnly: true,
    setReadOnly: vi.fn(),
    attach,
    detach,
    focusTerminal: vi.fn(),
  }),
}))

describe('TerminalView Detach', () => {
  beforeEach(() => {
    detach.mockClear()
    attach.mockClear()
  })

  it('closes the local socket, reports the pane for grid removal, and still detaches without a handler', () => {
    const onDetach = vi.fn()
    const { unmount } = render(<TerminalView target="deck:0.0" onDetach={onDetach} />)

    fireEvent.click(screen.getByRole('button', { name: 'Detach' }))

    expect(detach).toHaveBeenCalledTimes(1)
    expect(onDetach).toHaveBeenCalledTimes(1)
    unmount()

    render(<TerminalView target="deck:0.0" />)
    fireEvent.click(screen.getByRole('button', { name: 'Detach' }))
    expect(detach).toHaveBeenCalledTimes(2)
  })
})

describe('terminal input permission', () => {
  const container = { current: document.createElement('div') }
  const wrapper = { current: null }

  beforeEach(() => {
    vi.stubGlobal('WebSocket', FixtureSocket)
    wire.ticket.mockReset().mockResolvedValue({ token: 'synthetic-ticket' })
    wire.data.mockReset().mockReturnValue({ dispose: () => {} })
    wire.send.mockReset()
  })
  afterEach(() => vi.unstubAllGlobals())

  it('keeps a pending ticket from opening an interactive socket after permission is lost', async () => {
    const { useTerminal } = await vi.importActual<typeof import('./useTerminal')>('./useTerminal')
    let finish!: () => void
    wire.ticket.mockReturnValue(new Promise(resolve => { finish = () => resolve({ token: 'synthetic-ticket' }) }))
    let allowed = true
    const { result } = renderHook(() => useTerminal(container, wrapper, null, { canInteract: () => allowed }))
    const pending = result.current.attach('fixture:0.0', 'interactive')
    expect(wire.ticket).toHaveBeenCalledOnce()
    allowed = false
    await act(async () => { finish(); await pending })
    expect(wire.data).not.toHaveBeenCalled()
    expect(result.current.readOnly).toBe(true)
    await act(async () => result.current.attach('fixture:0.0', 'interactive'))
    expect(wire.ticket).toHaveBeenCalledOnce()
  })

  it('drops queued terminal input when permission is lost before the socket is replaced', async () => {
    const { useTerminal } = await vi.importActual<typeof import('./useTerminal')>('./useTerminal')
    let allowed = true
    const { result } = renderHook(() => useTerminal(container, wrapper, null, { canInteract: () => allowed }))
    await act(async () => result.current.attach('fixture:0.0', 'interactive'))
    const receive = wire.data.mock.calls[0][0]
    receive('first fixture input')
    allowed = false
    receive('second fixture input')
    expect(wire.send.mock.calls).toEqual([['first fixture input']])
  })
})
