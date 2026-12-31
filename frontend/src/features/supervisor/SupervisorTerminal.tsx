import { useCallback, useEffect, useRef, useState } from 'react'
import { Eye, Image, Keyboard } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { useTerminal } from '@/features/cc-bridge/useTerminal'
import { fetchSupervisorTicket, supervisorTerminalUrl } from './api'
import { SupervisorAttachments } from './SupervisorAttachments'
import { useWindowSizeWhileTyping, type PaneSize } from './terminalSize'
import type { SupervisorSession } from './types'

const RECONNECT_DELAY = 2000
const WRITER_TEXT: Readonly<Record<string, string>> = {
  "the owner's terminal": 'You are typing in another tab.',
  'a paste': 'A screenshot is being pasted.',
  'break-glass': 'Someone is typing with the emergency key.',
}
const OTHER_WRITER_TEXT = 'Someone else is typing.'
const REFUSAL_TEXTS: ReadonlySet<string> = new Set([...Object.values(WRITER_TEXT), OTHER_WRITER_TEXT])
const CLOSE_TEXT: Readonly<Record<number, string>> = {
  4401: 'Sign in needed',
  4403: 'Not allowed',
  4404: 'The Supervisor’s pane is gone',
}
const CLOSE_REASON_TEXT: Readonly<Record<string, string>> = {
  terminal_ended: 'The Supervisor terminal ended unexpectedly.',
  terminal_error: 'The factory could not continue the Supervisor terminal.',
  heartbeat_timeout: 'The terminal connection timed out.',
  output_backlog: 'The terminal could not keep up with output.',
  snapshot_too_large: 'The terminal snapshot is too large.',
  detach: 'Terminal detached.',
  disconnect: 'Terminal connection interrupted.',
}
function closeText(code: number, reason: string): string {
  if (Object.hasOwn(CLOSE_REASON_TEXT, reason)) return CLOSE_REASON_TEXT[reason]
  if (code === 1000) return 'Terminal connection ended.'
  if (code === 1006) return 'Terminal connection interrupted.'
  return CLOSE_TEXT[code] ?? 'Terminal disconnected'
}
// #2568: the hub says when the pane's output pipe stopped, so the view does not freeze silently.
const UNAVAILABLE_TEXT: Readonly<Record<string, string>> = {
  pipe_closed: 'The pane’s output pipe stopped. An admin can check the layout.work_root check on the Installation page.',
  stream_folder_refused: 'The factory refused the Supervisor’s stream folder. An admin can find the folder and the reason in the controller log.',
  stream_setup_failed: 'The factory could not set up the Supervisor’s live output. An admin can find the cause in the controller log.',
}

export function SupervisorTerminal({ session, waiting }: { session: SupervisorSession; waiting: boolean }) {
  const containerRef = useRef<HTMLDivElement>(null)
  const wrapperRef = useRef<HTMLDivElement>(null)
  const sectionRef = useRef<HTMLElement>(null)
  const boxRef = useRef<HTMLDivElement>(null)
  const paneSize = useRef<PaneSize | null>(null)
  const mayType = session.my_role === 'type'
  const { attachTo, connected, readOnly, focusTerminal } = useTerminal(containerRef, wrapperRef, undefined, {
    canInteract: () => mayType,
  })
  const connection = useRef<ReturnType<typeof attachTo> | null>(null)
  const [notice, setNotice] = useState('')
  const [closed, setClosed] = useState<{ code: number; reason: string; reconnecting: boolean } | null>(null)
  const [unavailable, setUnavailable] = useState<string | null>(null)
  const [attempt, setAttempt] = useState(0)
  const [writer, setWriter] = useState<{ sessionId: number; id: string } | null>(null)
  const [busySession, setBusySession] = useState<number | null>(null)
  const [typeAgain, setTypeAgain] = useState(false)
  const [pasteOpen, setPasteOpen] = useState(false)
  const purpose = mayType ? 'type' : 'watch'
  const id = session.id
  const typing = mayType && !readOnly
  const sendSize = useCallback((size: PaneSize) => { connection.current?.sendControl({ type: 'resize', ...size }) }, [])
  useWindowSizeWhileTyping(connected && typing, sectionRef, boxRef, paneSize, sendSize)
  const writerId = connected && typing && writer?.sessionId === id ? writer.id : null

  useEffect(() => {
    let active = true
    let retried = false
    let timer: number | undefined
    function open() {
      let connectionId: string | undefined
      let typingOrLost = false
      function recordClose(code: number, reason: string, reconnecting: boolean) {
        setWriter(null)
        setBusySession(null)
        setPasteOpen(false)
        setNotice('')
        setUnavailable(null)
        if (typingOrLost) setTypeAgain(true)
        setClosed({ code, reason, reconnecting })
      }
      connection.current = attachTo({
        async fetchTicket() {
          const ticket = await fetchSupervisorTicket(id, purpose)
          connectionId = ticket.connection_id
          return ticket
        },
        url: supervisorTerminalUrl(id, purpose),
        noResize: true,
        onControl(message) {
          switch (message.type) {
            case 'size':
              if (Number(message.cols) > 0 && Number(message.rows) > 0) {
                paneSize.current = { cols: Number(message.cols), rows: Number(message.rows) }
              }
              break
            case 'ping': connection.current?.sendControl({ type: 'pong' }); break
            case 'mode':
              setNotice('')
              setWriter(message.readOnly === false && connectionId ? { sessionId: id, id: connectionId } : null)
              if (message.readOnly === false) {
                setBusySession(null)
                typingOrLost = true
                setTypeAgain(false)
              } else if (message.readOnly === true) {
                typingOrLost = false
              }
              break
            case 'writer_status':
              if (typeof message.busy !== 'boolean') break
              setBusySession(message.busy ? id : null)
              // #3623: the new status replaces an older refusal to type. Other notices stay.
              setNotice((current) => REFUSAL_TEXTS.has(current) ? '' : current)
              break
            case 'writer_busy':
              setWriter(null)
              setPasteOpen(false)
              setNotice(typeof message.holder === 'string' && Object.hasOwn(WRITER_TEXT, message.holder)
                ? WRITER_TEXT[message.holder] : OTHER_WRITER_TEXT)
              break
            case 'writer_lost':
              typingOrLost = true
              setWriter(null)
              setPasteOpen(false)
              setTypeAgain(true)
              setNotice('Someone else took over typing')
              break
            case 'pane_busy': setNotice('The Supervisor’s pane is busy.'); break
            case 'input_limited': setNotice('Input was limited. Try typing more slowly.'); break
            case 'output_unavailable':
              setUnavailable(typeof message.reason === 'string' && Object.hasOwn(UNAVAILABLE_TEXT, message.reason)
                ? UNAVAILABLE_TEXT[message.reason] : 'The pane’s output stopped.')
              break
            case 'output_available': setUnavailable(null); break
            case 'closed':
              if (typeof message.code === 'number') {
                recordClose(message.code, typeof message.reason === 'string' ? message.reason : '', false)
              }
              break
          }
        },
        onClose(code, reason) {
          if (!active) return
          const reconnecting = !typingOrLost && !retried && (code === 1001 || code === 1006)
          recordClose(code, reason, reconnecting)
          if (reconnecting) {
            retried = true
            timer = window.setTimeout(() => { setClosed(null); open() }, RECONNECT_DELAY)
          }
        },
      })
    }
    open()
    return () => {
      active = false
      window.clearTimeout(timer)
      connection.current?.detach()
      connection.current = null
    }
  }, [attachTo, attempt, id, purpose])

  function setMode(readOnlyMode: boolean) {
    if (!readOnlyMode && typing) return
    if (!mayType || !connection.current?.sendControl({ type: 'mode', readOnly: readOnlyMode })) return
    if (!readOnlyMode) focusTerminal()
  }

  const disconnected = closed !== null && !closed.reconnecting
  const attached = connected && closed === null
  const anotherTerminalIsTyping = mayType && attached && !typing && busySession === id
  const live = attached && unavailable === null
  function reconnect() {
    setClosed(null)
    setUnavailable(null)
    setAttempt((n) => n + 1)
  }
  return <>
    <section ref={sectionRef} aria-label="Supervisor terminal" className="min-w-0 overflow-hidden rounded-lg border bg-card">
      {waiting && (
        <div role="status" className="border-b border-warning/40 bg-warning/10 px-4 py-2 text-sm">
          <strong>Waiting for input</strong>
          {mayType && <p>Your Supervisor asked a question. Press Type to answer it.</p>}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-b bg-background px-3 py-2 text-sm">
        {mayType ? (
          <div role="group" aria-label="Terminal mode" className="flex gap-0.5 rounded-md border p-0.5">
            <Button type="button" size="sm" variant={typing ? 'ghost' : 'secondary'} aria-pressed={!typing}
              className="gap-1" onClick={() => setMode(true)} disabled={!attached}><Eye className="size-4" />Watch</Button>
            <Button type="button" size="sm" variant={typing ? 'default' : 'ghost'} aria-pressed={typing}
              className="gap-1" onClick={() => setMode(false)} disabled={!attached || anotherTerminalIsTyping}><Keyboard className="size-4" />{typeAgain ? 'Type again' : 'Type'}</Button>
          </div>
        ) : <span className="flex items-center gap-1.5 font-medium"><Eye className="size-4" />Watch only</span>}
        <span className={cn('inline-flex items-center gap-1.5', live ? 'text-success' : 'text-muted-foreground')}>
          <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />
          {closed?.reconnecting ? 'Reconnecting…' : live ? 'Connected' : attached ? 'No live output'
            : disconnected ? 'Disconnected' : 'Connecting…'}
        </span>
        {typing && <span role="status">You are typing in this tab.</span>}
        {typing && <Button type="button" size="sm" variant="outline" className="sm:ml-auto" onClick={() => setMode(true)}>Stop typing</Button>}
        {mayType && <Button type="button" size="sm" variant="outline" disabled={!writerId}
          onClick={() => setPasteOpen(true)}><Image aria-hidden="true" />Paste screenshot</Button>}
      </div>
      {(anotherTerminalIsTyping || notice) && <p role="status" className="border-b bg-muted/40 px-4 py-2 text-sm">
        {anotherTerminalIsTyping ? 'Someone else is typing' : notice}
      </p>}
      {connected && unavailable !== null && (
        <div role="status" className="flex flex-wrap items-center gap-2 border-b border-warning/40 bg-warning/10 px-4 py-2 text-sm">
          <span><strong>Live output is unavailable.</strong> {unavailable}</span>
          <Button type="button" size="sm" variant="outline" onClick={reconnect}>Reconnect</Button>
        </div>
      )}
      {closed !== null && (
        <div role="status" className="flex flex-wrap items-center gap-2 border-b px-4 py-2 text-sm">
          <span className="font-semibold">{closeText(closed.code, closed.reason)}</span>
          {disconnected && !CLOSE_TEXT[closed.code] && (
            <Button type="button" size="sm" variant="outline" onClick={reconnect}>Reconnect</Button>
          )}
        </div>
      )}
      {/* The box is as high as the rows of the pane. A narrow box scrolls sideways, so the page does not (#3385). */}
      <div ref={wrapperRef} className={cn('min-w-0 bg-[#0c1521] p-3', typing && 'outline-2 -outline-offset-2 outline-primary')}>
        <div ref={boxRef} className="overflow-x-auto overflow-y-hidden">
          <div ref={containerRef} className="w-max min-w-full" />
        </div>
      </div>
      {!mayType && <p className="border-t px-4 py-2 text-sm text-muted-foreground">You can watch this Supervisor but not type.</p>}
    </section>
    {mayType && <SupervisorAttachments key={id} sessionId={id} writerId={writerId}
      pasteOpen={pasteOpen} onPasteOpenChange={setPasteOpen} />}
  </>
}
