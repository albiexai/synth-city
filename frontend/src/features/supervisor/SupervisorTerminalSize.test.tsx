import type { Terminal } from '@xterm/xterm'
import { act, cleanup, fireEvent, render, renderHook, waitFor } from '@testing-library/react'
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
  vi.useRealTimers()
  vi.restoreAllMocks()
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

/** A cell of 8 by 16 pixels. 74 pixels of the section are not the screen, and 14 are for the scrollbar. */
function layOut(width: number, height: number) {
  const view = { width, height }
  const rect = (box: { width: number; height: number }) => ({ ...box, x: 0, y: 0, top: 0, left: 0, right: 0, bottom: 0, toJSON() {} })
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    const screen = { width: (box.term?.cols ?? 80) * 8, height: (box.term?.rows ?? 24) * 16 }
    return rect(this.classList.contains('xterm-screen') ? screen : { width: view.width, height: screen.height + 74 })
  })
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(() => view.width)
  vi.spyOn(window, 'innerHeight', 'get').mockImplementation(() => view.height)
  return view
}
const sizes = (socket: FixtureSocket) => socket.send.mock.calls.map(([message]) => JSON.parse(message)).filter(({ type }) => type === 'resize')
async function typingIn(width: number, height: number) {
  const view = layOut(width, height)
  render(<SupervisorTerminal session={session} waiting={false} />)
  const socket = await opened()
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  act(() => socket.receive({ type: 'size', cols: 80, rows: 24 }))
  expect(sizes(socket)).toEqual([]) // it only watches
  act(() => socket.receive({ type: 'mode', readOnly: false }))
  return { view, socket }
}
const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })

it.each([['wide', 1454, 874, 180, 50], ['narrow', 374, 474, 45, 25]])('sends the size of a %s window when typing starts', async (_, width, height, cols, rows) => {
  const { socket } = await typingIn(width, height)
  expect(sizes(socket)).toEqual([{ type: 'resize', cols, rows }])
})

it('sends one size after a drag of the window, and none for a size message', async () => {
  const { view, socket } = await typingIn(1454, 874)
  act(() => socket.receive({ type: 'size', cols: 180, rows: 50 }))
  await pass(1000)
  expect(sizes(socket)).toHaveLength(1)

  for (const width of [1400, 1300, 1200, 1054]) {
    view.width = width
    fireEvent(window, new Event('resize'))
    await pass(299)
  }
  expect(sizes(socket)).toHaveLength(1)
  await pass(1)
  expect(sizes(socket).slice(1)).toEqual([{ type: 'resize', cols: 130, rows: 50 }])
  // The controller can answer with another size, such as its limit. The page does not ask again.
  act(() => socket.receive({ type: 'size', cols: 90, rows: 30 }))
  act(() => box.resized.forEach((callback) => callback())) // the box grew or shrank with its rows
  await pass(1000)
  expect(sizes(socket)).toHaveLength(2)
})

it.each([
  ['stops typing', { type: 'mode', readOnly: true }], ['loses the typing right to another tab', { type: 'writer_lost' }],
])('sends no size after this tab %s', async (_, message) => {
  const { view, socket } = await typingIn(1454, 874)
  view.width = 1054
  fireEvent(window, new Event('resize'))
  act(() => socket.receive(message))
  await pass(1000)
  fireEvent(window, new Event('resize'))
  await pass(1000)
  expect(sizes(socket)).toHaveLength(1)
  // The next time it types, it sends the size of its window again.
  act(() => socket.receive({ type: 'mode', readOnly: false }))
  expect(sizes(socket).slice(1)).toEqual([{ type: 'resize', cols: 130, rows: 50 }])
})
