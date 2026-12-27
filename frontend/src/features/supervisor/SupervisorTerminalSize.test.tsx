import type { Terminal } from '@xterm/xterm'
import { act, cleanup, render, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useTerminal } from '@/features/cc-bridge/useTerminal'
import { SupervisorTerminal } from './SupervisorTerminal'
import type { SupervisorSession } from './types'

// The real terminal library runs here (#3385). Only the box is made up: jsdom has no layout, and this one holds 21 rows.
const box = vi.hoisted(() => ({ cols: 74, rows: 21, fits: 0, term: null as Terminal | null, resized: [] as (() => void)[] }))

vi.mock('@xterm/addon-fit', () => ({
  FitAddon: class {
    activate(term: Terminal) { box.term = term }
    dispose() {}
    proposeDimensions() { return { cols: box.cols, rows: box.rows } }
    fit() {
      box.fits += 1
      box.term?.resize(box.cols, box.rows)
    }
  },
}))
vi.mock('./api', () => ({
  fetchSupervisorTicket: async () => ({ token: 'fixture-ticket', connection_id: 'fixture-connection' }),
  listSupervisorAttachments: async () => [],
  supervisorTerminalUrl: () => 'ws://localhost/fixture-terminal',
}))
vi.mock('@/features/cc-bridge/api', () => ({
  fetchTerminalToken: async () => ({ token: 'fixture-ticket' }),
  buildTerminalWsUrl: () => 'ws://localhost/fixture-agent',
}))

class FixtureSocket extends EventTarget {
  static OPEN = 1
  static last: FixtureSocket | undefined
  readyState = 1
  onopen?: () => void
  onmessage?: (event: MessageEvent) => void
  send = vi.fn<(message: string) => void>()
  constructor() { super(); FixtureSocket.last = this }
  receive(data: object | string) {
    const bytes = typeof data === 'string' ? Uint8Array.from(new TextEncoder().encode(data)).buffer : JSON.stringify(data)
    this.onmessage?.(new MessageEvent('message', { data: bytes }))
  }
  close() { this.readyState = 3 }
}

beforeEach(() => {
  Object.assign(box, { cols: 74, rows: 21, fits: 0, term: null, resized: [] })
  FixtureSocket.last = undefined
  vi.stubGlobal('WebSocket', FixtureSocket)
  vi.stubGlobal('matchMedia', () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} }))
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { box.resized.push(callback) }
    observe() {}
    disconnect() {}
  })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const frame = () => act(async () => { await new Promise((resolve) => requestAnimationFrame(resolve)) })

async function opened() {
  await waitFor(() => expect(FixtureSocket.last).toBeDefined())
  const socket = FixtureSocket.last!
  act(() => socket.onopen?.())
  await frame()
  return socket
}

async function resizeBox(cols: number, rows: number) {
  Object.assign(box, { cols, rows })
  act(() => box.resized.forEach((callback) => callback()))
  await frame()
}

/** The rows on the screen, once the terminal has read everything it got. */
async function screenRows() {
  const term = box.term!
  await new Promise<void>((resolve) => term.write('', resolve))
  const { viewportY } = term.buffer.active
  return Array.from({ length: term.rows }, (_, row) => term.buffer.active.getLine(viewportY + row)?.translateToString(true) ?? '')
}

const session: SupervisorSession = {
  id: 21, actor_id: 3, owner_user_id: 1, preset_id: 5, scope_id: 7, provider: 'claude-code', model: null, effort: null,
  state: 'running', created_at: '', started_at: null, ended_at: null, end_reason: null, my_role: 'type', can_restart: false, can_resume: false,
}
// What pane_hub.py sends: every row of the pane, then the cursor on the input line.
const paneRows = (rows: number) => Array.from({ length: rows }, (_, row) => (row === rows - 4 ? '> ' : `row ${row + 1}`))
const snapshot = (rows: number) => `\x1b[0m\x1b[H\x1b[2J${paneRows(rows).join('\r\n')}\x1b[0m\x1b[${rows - 3};3H`

it('shows typed text on the input line, whatever the box holds', async () => {
  render(<SupervisorTerminal session={session} waiting={false} />)
  const socket = await opened()
  act(() => {
    socket.receive({ type: 'size', cols: 80, rows: 24 })
    socket.receive(snapshot(24))
    // The harness answers a key with the row of its own screen.
    socket.receive('\x1b[21;3Hhello')
  })
  const expected = paneRows(24)
  expected[20] = '> hello'
  expect(await screenRows()).toEqual(expected)

  // A person at the host makes the pane larger.
  act(() => {
    socket.receive({ type: 'size', cols: 100, rows: 30 })
    socket.receive(snapshot(30))
    socket.receive('\x1b[27;3Hagain')
  })
  const larger = paneRows(30)
  larger[26] = '> again'
  expect(await screenRows()).toEqual(larger)
  expect(box.term?.cols).toBe(100)
})

it('keeps the size of the pane when the box changes, and never sends its own', async () => {
  render(<SupervisorTerminal session={session} waiting={false} />)
  const socket = await opened()
  act(() => socket.receive({ type: 'size', cols: 80, rows: 24 }))
  await resizeBox(40, 12)
  await resizeBox(200, 60)
  for (const wrong of [{ cols: 0, rows: 24 }, { cols: 80, rows: 1.5 }, { cols: '90', rows: 30 }, { cols: 90 }, { cols: 90, rows: 10_001 }]) {
    act(() => socket.receive({ type: 'size', ...wrong }))
  }
  expect([box.term?.cols, box.term?.rows]).toEqual([80, 24])
  expect(box.fits).toBe(0)
  expect(socket.send).not.toHaveBeenCalled()
})

it.each(['an agent pane', 'a ticketed terminal that may resize'])('still fits %s to its box and sends the size', async (kind) => {
  const refs = [{ current: document.createElement('div') }, { current: document.createElement('div') }] as const
  const { result } = renderHook(() => useTerminal(...refs))
  act(() => {
    if (kind === 'an agent pane') void result.current.attach('fixture', 'readonly')
    else result.current.attachTo({
      fetchTicket: async () => ({ token: 'fixture-ticket' }), url: 'ws://localhost/fixture', noResize: false, onControl() {}, onClose() {},
    })
  })
  const socket = await opened()
  expect([box.term?.cols, box.term?.rows]).toEqual([74, 21])
  expect(socket.send).toHaveBeenLastCalledWith('{"type":"resize","cols":74,"rows":21}')
  await resizeBox(100, 40)
  expect([box.term?.cols, box.term?.rows]).toEqual([100, 40])
  expect(socket.send).toHaveBeenLastCalledWith('{"type":"resize","cols":100,"rows":40}')
  act(() => socket.receive({ type: 'size', cols: 80, rows: 24 }))
  expect([box.term?.cols, box.term?.rows]).toEqual([100, 40])
})
