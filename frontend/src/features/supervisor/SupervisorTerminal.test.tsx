import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useTerminal } from '@/features/cc-bridge/useTerminal'
import { fetchSupervisorTicket, pasteSupervisorAttachment } from './api'
import { SupervisorTerminal } from './SupervisorTerminal'
import type { SupervisorSession } from './types'

const terminal = vi.hoisted(() => ({
  write: vi.fn(),
  writeln: vi.fn(),
  input: vi.fn(),
  receiveInput: null as ((data: string) => void) | null,
  resize: null as ((dimensions: { rows: number; cols: number }) => void) | null,
  keys: null as ((event: KeyboardEvent) => boolean) | null,
  fitWrapper: null as (() => void) | null,
}))

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    options = {}
    write = terminal.write
    writeln = terminal.writeln
    input = terminal.input
    loadAddon() {}
    open() {}
    clear() {}
    focus() {}
    dispose() {}
    attachCustomKeyEventHandler(handler: typeof terminal.keys) { terminal.keys = handler }
    onData(handler: typeof terminal.receiveInput) {
      terminal.receiveInput = handler
      return { dispose() {} }
    }
    onResize(handler: typeof terminal.resize) {
      terminal.resize = handler
      return { dispose() {} }
    }
  },
}))
vi.mock('@xterm/addon-fit', () => ({
  FitAddon: class {
    fit() { terminal.resize?.({ cols: 80, rows: 24 }) }
    proposeDimensions() { return { cols: 80, rows: 24 } }
  },
}))
vi.mock('@xterm/addon-webgl', () => ({ WebglAddon: class {} }))
vi.mock('@xterm/addon-web-links', () => ({ WebLinksAddon: class {} }))
vi.mock('./api', () => ({
  fetchSupervisorTicket: vi.fn(async () => ({ token: 'fixture-ticket', connection_id: 'fixture-connection' })),
  listSupervisorAttachments: vi.fn(async () => [{ id: 8, original_filename: 'board.png' }]),
  pasteSupervisorAttachment: vi.fn(async () => undefined),
  supervisorTerminalUrl: (id: number, purpose: string) => `ws://localhost/api/v1/supervisor-sessions/${id}/terminal?purpose=${purpose}`,
}))

class FixtureSocket extends EventTarget {
  static OPEN = 1
  static instances: FixtureSocket[] = []
  readyState = 0
  binaryType = ''
  onopen?: () => void
  onclose?: (event: CloseEvent) => void
  onmessage?: (event: MessageEvent) => void
  send = vi.fn<(message: string) => void>()
  readonly url: string
  readonly protocols: string[]

  constructor(url: string, protocols: string[]) {
    super()
    this.url = url
    this.protocols = protocols
    FixtureSocket.instances.push(this)
  }

  open() {
    this.readyState = FixtureSocket.OPEN
    this.onopen?.()
  }

  receive(message: object | string | ArrayBuffer) {
    this.onmessage?.(new MessageEvent('message', { data: typeof message === 'string' || message instanceof ArrayBuffer ? message : JSON.stringify(message) }))
  }

  close(code = 1000, reason = '') {
    this.readyState = 3
    const event = new CloseEvent('close', { code, reason })
    this.onclose?.(event)
    this.dispatchEvent(event)
  }
}

beforeEach(() => {
  FixtureSocket.instances = []
  vi.clearAllMocks()
  terminal.resize = terminal.receiveInput = terminal.keys = null
  vi.stubGlobal('WebSocket', FixtureSocket)
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { terminal.fitWrapper = callback }
    observe() {}
    disconnect() {}
  })
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function socketAt(index = 0) {
  await waitFor(() => expect(FixtureSocket.instances[index]).toBeDefined())
  const socket = FixtureSocket.instances[index]
  act(() => socket.open())
  return socket
}

const session: SupervisorSession = {
  id: 21, actor_id: 3, owner_user_id: 1, preset_id: 5, scope_id: 7, provider: 'claude-code', model: null, effort: null,
  state: 'running', created_at: '', started_at: null, ended_at: null, end_reason: null, my_role: 'type',
}

it('uses only the writer reference of the connected Type terminal for screenshot paste', async () => {
  render(<SupervisorTerminal session={session} waiting={false} />)
  const socket = await socketAt()
  const open = screen.getByRole('button', { name: 'Paste screenshot' })
  expect(open).toBeDisabled()
  act(() => socket.receive({ type: 'mode', readOnly: false }))
  expect(open).toBeEnabled()
  fireEvent.click(open)
  fireEvent.click(await screen.findByRole('button', { name: 'Paste and submit' }))
  await waitFor(() => expect(pasteSupervisorAttachment).toHaveBeenCalledWith(21, 8, 'fixture-connection', true))
  act(() => socket.receive({ type: 'writer_lost' }))
  expect(open).toBeDisabled()
  expect(document.body).not.toHaveTextContent('fixture-connection')
})

it('negotiates the ticket, isolates terminal keys and resize, and exposes control messages and the final close code', async () => {
  const containerRef = { current: document.createElement('div') }
  const wrapperRef = { current: document.createElement('div') }
  const onControl = vi.fn()
  const onClose = vi.fn()
  const onLeaderNavigate = vi.fn()
  const { result } = renderHook(() => useTerminal(containerRef, wrapperRef, undefined, { target: 'fixture', onLeaderNavigate }))
  let connection!: ReturnType<ReturnType<typeof useTerminal>['attachTo']>
  act(() => {
    connection = result.current.attachTo({
      fetchTicket: async () => ({ token: 'fixture-ticket' }),
      url: 'wss://factory.invalid/terminal',
      noResize: true,
      onControl,
      onClose,
    })
  })
  const socket = await socketAt()
  expect(socket.protocols).toEqual(['deck-terminal.fixture-ticket'])
  act(() => {
    terminal.fitWrapper?.()
    terminal.resize?.({ cols: 90, rows: 30 })
  })
  await act(async () => { await new Promise((resolve) => requestAnimationFrame(resolve)) })
  expect(socket.send).not.toHaveBeenCalled()
  const leader = new KeyboardEvent('keydown', { code: 'Space', key: ' ', ctrlKey: true })
  const switcher = new KeyboardEvent('keydown', { key: 'k', ctrlKey: true })
  const stopLeader = vi.spyOn(leader, 'stopPropagation')
  const stopSwitcher = vi.spyOn(switcher, 'stopPropagation')
  expect(terminal.keys?.(leader)).toBe(true)
  expect(terminal.keys?.(switcher)).toBe(true)
  expect(stopLeader).toHaveBeenCalled()
  expect(stopSwitcher).toHaveBeenCalled()
  expect(onLeaderNavigate).not.toHaveBeenCalled()
  const control = { type: 'closed', code: 4401, reason: 'access_ended' }
  expect(connection.sendControl({ type: 'pong' })).toBe(true)
  expect(socket.send).toHaveBeenCalledWith('{"type":"pong"}')
  act(() => {
    terminal.write.mockClear()
    socket.receive({ type: 'writer_busy', holder: 'a paste' })
    socket.receive(control)
    socket.close(1006)
  })
  expect(onControl).toHaveBeenCalledWith({ type: 'writer_busy', holder: 'a paste' })
  expect(onControl).toHaveBeenCalledWith(control)
  expect(terminal.write).not.toHaveBeenCalled()
  expect(onClose).toHaveBeenCalledWith(4401, 'access_ended')
})

it('watches with a type ticket and only forwards input after writer acknowledgement', async () => {
  render(<SupervisorTerminal session={session} waiting />)
  const socket = await socketAt()
  expect(fetchSupervisorTicket).toHaveBeenCalledWith(21, 'type')
  expect(screen.getByText('Waiting for input')).toBeVisible()
  terminal.receiveInput?.('discarded before mode')
  expect(socket.send).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: /^Type$/ }))
  expect(socket.send).toHaveBeenLastCalledWith('{"type":"mode","readOnly":false}')
  terminal.receiveInput?.('discarded before acknowledgement')
  expect(socket.send).toHaveBeenCalledTimes(1)
  act(() => socket.receive({ type: 'writer_busy', holder: "the owner's terminal" }))
  expect(screen.getByText('You are typing in another tab.')).toBeVisible()
  expect(screen.getByRole('button', { name: /^Watch$/ })).toHaveAttribute('aria-pressed', 'true')

  fireEvent.click(screen.getByRole('button', { name: /^Type$/ }))
  act(() => socket.receive({ type: 'mode', readOnly: false }))
  expect(screen.getByText('You are typing in this tab.')).toBeVisible()
  terminal.receiveInput?.('fixture input')
  expect(socket.send).toHaveBeenLastCalledWith('fixture input')
  act(() => socket.receive({ type: 'writer_lost' }))
  expect(screen.getByText('Someone else took over typing')).toBeVisible()
  terminal.receiveInput?.('discarded after takeover')
  expect(socket.send).toHaveBeenLastCalledWith('fixture input')

  fireEvent.click(screen.getByRole('button', { name: /^Type$/ }))
  act(() => socket.receive({ type: 'mode', readOnly: false }))
  fireEvent.click(screen.getByRole('button', { name: 'Stop typing' }))
  expect(socket.send).toHaveBeenLastCalledWith('{"type":"mode","readOnly":true}')
  expect(screen.getByRole('button', { name: /^Watch$/ })).toHaveAttribute('aria-pressed', 'true')
})

it('says when live output is unavailable and reconnects on request', async () => {
  render(<SupervisorTerminal session={session} waiting={false} />)
  const socket = await socketAt()
  act(() => socket.receive({ type: 'surprise' }))
  expect(screen.queryByText(/Live output is unavailable/)).toBeNull()
  expect(screen.getByText('Connected')).toBeInTheDocument()
  act(() => socket.receive({ type: 'output_unavailable', reason: 'pipe_closed' }))
  expect(screen.getByText(/Live output is unavailable/).closest('[role="status"]'))
    .toHaveTextContent('The pane’s output pipe stopped. An admin can check the layout.work_root check on the Installation page.')
  expect(screen.getByText('No live output')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
  const next = await socketAt(1)
  expect(screen.queryByText(/Live output is unavailable/)).toBeNull()
  act(() => next.receive({ type: 'output_unavailable', reason: 'stream_folder_refused' }))
  expect(screen.getByText(/Live output is unavailable/).closest('[role="status"]'))
    .toHaveTextContent('The factory refused the Supervisor’s stream folder. An admin can find the folder and the reason in the controller log.')
})

it('keeps watcher input disabled and answers terminal pings', async () => {
  render(<SupervisorTerminal session={{ ...session, my_role: 'watch' }} waiting={false} />)
  const socket = await socketAt()
  expect(fetchSupervisorTicket).toHaveBeenCalledWith(21, 'watch')
  expect(socket.url).toMatch(/purpose=watch$/)
  expect(screen.queryByRole('button', { name: /^Type$/ })).toBeNull()
  act(() => socket.receive({ type: 'mode', readOnly: false }))
  terminal.receiveInput?.('discarded')
  act(() => socket.receive({ type: 'ping' }))
  expect(socket.send.mock.calls).toEqual([['{"type":"pong"}']])
})

it.each([
  [4401, 'Sign in needed'],
  [4403, 'Not allowed'],
  [4404, 'The Supervisor’s pane is gone'],
] as const)('shows fixed close text for %s without reconnecting', async (code, text) => {
  vi.useFakeTimers()
  render(<SupervisorTerminal session={session} waiting={false} />)
  await act(async () => { await Promise.resolve() })
  const socket = FixtureSocket.instances[0]
  act(() => {
    socket.open()
    socket.receive({ type: 'closed', code, reason: 'fixture server detail' })
    socket.close(1006)
  })
  expect(screen.getByText(text)).toBeVisible()
  expect(screen.queryByText('fixture server detail')).not.toBeInTheDocument()
  await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
  expect(fetchSupervisorTicket).toHaveBeenCalledTimes(1)
})

it.each([1001, 1006])('fetches one fresh ticket after close %s, then offers manual reconnect', async (code) => {
  vi.useFakeTimers()
  vi.mocked(fetchSupervisorTicket)
    .mockResolvedValueOnce({ token: 'first-fixture', connection_id: 'first-writer' })
    .mockResolvedValueOnce({ token: 'second-fixture', connection_id: 'second-writer' })
  render(<SupervisorTerminal session={session} waiting={false} />)
  await act(async () => { await Promise.resolve() })
  act(() => {
    FixtureSocket.instances[0].open()
    FixtureSocket.instances[0].receive({ type: 'mode', readOnly: false })
  })
  const paste = screen.getByRole('button', { name: 'Paste screenshot' })
  expect(paste).toBeEnabled()
  act(() => FixtureSocket.instances[0].close(code))
  expect(paste).toBeDisabled()
  expect(screen.getByText('Reconnecting…')).toBeVisible()
  await act(async () => { await vi.advanceTimersByTimeAsync(1999) })
  expect(fetchSupervisorTicket).toHaveBeenCalledTimes(1)
  await act(async () => { await vi.advanceTimersByTimeAsync(1) })
  expect(FixtureSocket.instances[1].protocols).toEqual(['deck-terminal.second-fixture'])
  act(() => FixtureSocket.instances[1].open())
  expect(paste).toBeDisabled()
  act(() => FixtureSocket.instances[1].receive({ type: 'mode', readOnly: false }))
  expect(paste).toBeEnabled()
  fireEvent.click(paste)
  await act(async () => { await Promise.resolve() })
  fireEvent.click(screen.getByRole('button', { name: 'Paste and submit' }))
  expect(pasteSupervisorAttachment).toHaveBeenLastCalledWith(21, 8, 'second-writer', true)
  await act(async () => { await Promise.resolve() })
  act(() => FixtureSocket.instances[1].close(code))
  await act(async () => { await vi.advanceTimersByTimeAsync(3000) })
  expect(fetchSupervisorTicket).toHaveBeenCalledTimes(2)
  fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
  await act(async () => { await Promise.resolve() })
  expect(fetchSupervisorTicket).toHaveBeenCalledTimes(3)
})
