import { useRef, useCallback, useState, useEffect, useLayoutEffect } from 'react'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import { WebglAddon } from '@xterm/addon-webgl'
import { WebLinksAddon } from '@xterm/addon-web-links'
import '@xterm/xterm/css/xterm.css'
import { fetchTerminalToken, buildTerminalWsUrl } from './api'
import type { TeamSlotTerminalTheme } from '@/lib/agentTeamColors'
import type { LeaderNavigationDirection } from './types'
import { credentialFor, type DirectorCredential } from '@/lib/authHeaders'
import { ApiHttpError, assertMaySend } from '@/lib/api'

const DEFAULT_TERMINAL_THEME: TeamSlotTerminalTheme = {
  background: '#0c1521',
  foreground: '#f7f5f0',
  cursor: '#f06d46',
  selectionBackground: '#3d5a8066',
}

const LEADER_TIMEOUT_MS = 2000
const LEADER_PREFIX_INPUT = '\x00'

interface TerminalShortcutOptions {
  target?: string | null
  onLeaderNavigate?: (sourceTarget: string, direction: LeaderNavigationDirection) => void
  onLeaderStateChange?: (sourceTarget: string, active: boolean) => void
  onRequestModeChange?: () => void
  canInteract?: () => boolean
}

export interface TerminalControl {
  type: string
  [key: string]: unknown
}

interface TicketedTerminal {
  fetchTicket: () => Promise<{ token: string }>
  url: string
  /** The pane keeps its own size. The terminal takes it from `size` frames and never fits itself to its box (#3385). */
  noResize: boolean
  onControl: (message: TerminalControl) => void
  onClose: (code: number, reason: string) => void
}

// tmux allows no window larger than this.
const MAX_PANE_SIDE = 10_000

function isPaneSide(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1 && value <= MAX_PANE_SIDE
}

function isLeaderPrefix(event: KeyboardEvent): boolean {
  return (
    event.ctrlKey
    && !event.altKey
    && !event.metaKey
    && !event.shiftKey
    && (event.code === 'Space' || event.key === ' ' || event.key === 'Spacebar')
  )
}

function keyHasCommandModifier(event: KeyboardEvent): boolean {
  return event.ctrlKey || event.altKey || event.metaKey
}

function shortcutDirection(event: KeyboardEvent): LeaderNavigationDirection | null {
  if (keyHasCommandModifier(event)) return null
  if (event.key === 'ArrowLeft') return 'prev'
  if (event.key === 'ArrowRight') return 'next'
  if (/^[1-4]$/.test(event.key)) return Number(event.key)
  return null
}

export function useTerminal(
  containerRef: React.RefObject<HTMLDivElement | null>,
  wrapperRef: React.RefObject<HTMLDivElement | null>,
  terminalTheme?: TeamSlotTerminalTheme | null,
  shortcutOptions: TerminalShortcutOptions = {},
) {
  const termRef = useRef<Terminal | null>(null)
  const fitAddonRef = useRef<FitAddon | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const themeRef = useRef<TeamSlotTerminalTheme>(terminalTheme ?? DEFAULT_TERMINAL_THEME)
  const sourceTargetRef = useRef<string | null>(shortcutOptions.target ?? null)
  const onLeaderNavigateRef = useRef(shortcutOptions.onLeaderNavigate)
  const onLeaderStateChangeRef = useRef(shortcutOptions.onLeaderStateChange)
  const onRequestModeChangeRef = useRef(shortcutOptions.onRequestModeChange)
  const canInteract = useRef(shortcutOptions.canInteract)
  const attachSequenceRef = useRef(0)
  const ticketedRef = useRef<TicketedTerminal | null>(null)
  const leaderArmedRef = useRef(false)
  const leaderTimeoutRef = useRef<number | null>(null)
  const [connected, setConnected] = useState(false)
  const [readOnly, setReadOnlyState] = useState(true)
  const readOnlyRef = useRef(true)
  const setSocketReadOnly = useCallback((value: boolean) => {
    readOnlyRef.current = value
    setReadOnlyState(value)
  }, [])

  useLayoutEffect(() => {
    canInteract.current = shortcutOptions.canInteract
  }, [shortcutOptions.canInteract])

  useEffect(() => {
    sourceTargetRef.current = shortcutOptions.target ?? null
    onLeaderNavigateRef.current = shortcutOptions.onLeaderNavigate
    onLeaderStateChangeRef.current = shortcutOptions.onLeaderStateChange
    onRequestModeChangeRef.current = shortcutOptions.onRequestModeChange
  }, [shortcutOptions.onLeaderNavigate, shortcutOptions.onLeaderStateChange, shortcutOptions.onRequestModeChange, shortcutOptions.target])

  const notifyLeaderState = useCallback((active: boolean) => {
    const sourceTarget = sourceTargetRef.current
    if (!sourceTarget) return
    onLeaderStateChangeRef.current?.(sourceTarget, active)
  }, [])

  const clearLeaderTimeout = useCallback(() => {
    if (leaderTimeoutRef.current === null) return
    window.clearTimeout(leaderTimeoutRef.current)
    leaderTimeoutRef.current = null
  }, [])

  const emitLeaderPrefix = useCallback(() => {
    termRef.current?.input(LEADER_PREFIX_INPUT)
  }, [])

  const disarmLeader = useCallback(() => {
    if (!leaderArmedRef.current) return
    clearLeaderTimeout()
    leaderArmedRef.current = false
    notifyLeaderState(false)
  }, [clearLeaderTimeout, notifyLeaderState])

  const armLeader = useCallback(() => {
    clearLeaderTimeout()
    leaderArmedRef.current = true
    notifyLeaderState(true)
    leaderTimeoutRef.current = window.setTimeout(() => {
      if (!leaderArmedRef.current) return
      leaderArmedRef.current = false
      leaderTimeoutRef.current = null
      emitLeaderPrefix()
      notifyLeaderState(false)
    }, LEADER_TIMEOUT_MS)
  }, [clearLeaderTimeout, emitLeaderPrefix, notifyLeaderState])

  const initTerminal = useCallback(() => {
    if (termRef.current || !containerRef.current) return

    const term = new Terminal({
      cursorBlink: true,
      fontSize: 14,
      fontFamily: "'JetBrains Mono', 'Fira Code', 'Cascadia Code', monospace",
      theme: themeRef.current,
    })

    const fitAddon = new FitAddon()
    term.loadAddon(fitAddon)
    term.loadAddon(new WebLinksAddon())

    term.open(containerRef.current)
    term.attachCustomKeyEventHandler((event) => {
      if (ticketedRef.current) {
        event.stopPropagation()
        return true
      }
      if (event.type !== 'keydown' || event.isComposing) return true
      if (!sourceTargetRef.current) return true

      if (!leaderArmedRef.current) {
        if (!isLeaderPrefix(event)) return true
        event.preventDefault()
        event.stopPropagation()
        armLeader()
        return false
      }

      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        disarmLeader()
        return false
      }

      const direction = shortcutDirection(event)
      if (direction !== null) {
        event.preventDefault()
        event.stopPropagation()
        const sourceTarget = sourceTargetRef.current
        if (!sourceTarget) return false
        disarmLeader()
        onLeaderNavigateRef.current?.(sourceTarget, direction)
        return false
      }

      if (!keyHasCommandModifier(event) && event.key.toLowerCase() === 'r') {
        event.preventDefault()
        event.stopPropagation()
        disarmLeader()
        onRequestModeChangeRef.current?.()
        return false
      }

      disarmLeader()
      emitLeaderPrefix()
      return true
    })

    try {
      term.loadAddon(new WebglAddon())
    } catch {
      // WebGL not available, canvas fallback is fine
    }

    if (!ticketedRef.current?.noResize) fitAddon.fit()
    termRef.current = term
    fitAddonRef.current = fitAddon
  }, [armLeader, containerRef, disarmLeader, emitLeaderPrefix])

  useEffect(() => {
    themeRef.current = terminalTheme ?? DEFAULT_TERMINAL_THEME
    if (!termRef.current) return
    termRef.current.options.theme = themeRef.current
  }, [terminalTheme])

  const connect = useCallback((
    term: Terminal, url: string, token: string, startReadOnly: boolean, ticketed: TicketedTerminal | null,
  ) => {
    if (wsRef.current) wsRef.current.close()
    term.clear()
    ticketedRef.current = ticketed
    setSocketReadOnly(startReadOnly)

    assertMaySend()
    const ws = new WebSocket(url, [`deck-terminal.${token}`])
    ws.binaryType = 'arraybuffer'
    wsRef.current = ws
    let remoteClose: { code: number; reason: string } | undefined

    ws.onopen = () => {
      if (wsRef.current !== ws) return
      setConnected(true)
      if (ticketed?.noResize) return
      requestAnimationFrame(() => {
        if (wsRef.current !== ws || ws.readyState !== WebSocket.OPEN) return
        fitAddonRef.current?.fit()
        const dims = fitAddonRef.current?.proposeDimensions()
        if (dims) {
          ws.send(JSON.stringify({ type: 'resize', cols: dims.cols, rows: dims.rows }))
        }
      })
    }

    ws.onmessage = (event) => {
      if (wsRef.current !== ws) return
      if (event.data instanceof ArrayBuffer) {
        term.write(new Uint8Array(event.data))
        return
      }
      const data: string = event.data
      let msg: TerminalControl | null
      try {
        msg = JSON.parse(data)
      } catch {
        term.write(data)
        return
      }
      if (ticketed && typeof msg?.type === 'string') {
        if (msg.type === 'closed' && typeof msg.code === 'number') {
          remoteClose = { code: msg.code, reason: typeof msg.reason === 'string' ? msg.reason : '' }
        }
        if (msg.type === 'size' && ticketed.noResize && isPaneSide(msg.cols) && isPaneSide(msg.rows)) {
          term.resize(msg.cols, msg.rows)
        }
        if (msg.type === 'mode' && typeof msg.readOnly === 'boolean') {
          setSocketReadOnly(msg.readOnly || canInteract.current?.() === false)
        } else if (['closed', 'writer_busy', 'writer_lost'].includes(msg.type)) {
          setSocketReadOnly(true)
        }
        ticketed.onControl(msg)
      } else if (ticketed || msg === null) {
        term.write(data)
      } else if (msg.type === 'error') {
        term.writeln(`\r\n\x1b[31mError: ${msg.message}\x1b[0m`)
      }
    }

    ws.onclose = (event) => {
      if (wsRef.current !== ws) return
      setConnected(false)
      if (ticketed) {
        setSocketReadOnly(true)
        ticketed.onClose(remoteClose?.code ?? event.code, remoteClose?.reason ?? event.reason)
      }
    }

    ws.onerror = () => {
      if (wsRef.current === ws) setConnected(false)
    }

    const onDataDisposable = term.onData((data) => {
      if (wsRef.current === ws && !readOnlyRef.current && canInteract.current?.() !== false && ws.readyState === WebSocket.OPEN) {
        ws.send(data)
      }
    })

    const onResizeDisposable = ticketed?.noResize ? undefined : term.onResize(({ cols, rows }) => {
      if (wsRef.current === ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'resize', cols, rows }))
      }
    })

    ws.addEventListener('close', () => {
      onDataDisposable.dispose()
      onResizeDisposable?.dispose()
    }, { once: true })
    return ws
  }, [setSocketReadOnly])

  const attach = useCallback(async (
    target: string,
    mode: 'readonly' | 'interactive' = 'readonly',
    credential?: DirectorCredential,
  ) => {
    if (mode === 'interactive' && canInteract.current?.() === false) return
    const sequence = ++attachSequenceRef.current
    initTerminal()
    const term = termRef.current
    if (!term) return
    const { token } = await fetchTerminalToken(target, mode, credential)

    // StrictMode or a later attachment may replace the terminal while the ticket is being fetched.
    if (termRef.current !== term || attachSequenceRef.current !== sequence) return
    if (mode === 'interactive' && canInteract.current?.() === false) return
    connect(term, buildTerminalWsUrl(target, mode), token, mode === 'readonly', null)
  }, [connect, initTerminal])

  const setReadOnly = useCallback(async (value: boolean, operatorToken?: string) => {
    const target = sourceTargetRef.current
    if (!target) return
    // A key the view holds goes as the session instead while one is stored (#2089, R1).
    await attach(target, value ? 'readonly' : 'interactive', operatorToken ? credentialFor(operatorToken) : undefined)
  }, [attach])

  const detach = useCallback(() => {
    attachSequenceRef.current += 1
    const socket = wsRef.current
    wsRef.current = null
    socket?.close()
    disarmLeader()
    setConnected(false)
    ticketedRef.current = null
    setSocketReadOnly(true)
    termRef.current?.clear()
    termRef.current?.writeln('\x1b[90mDetached.\x1b[0m')
  }, [disarmLeader, setSocketReadOnly])

  const attachTo = useCallback((options: TicketedTerminal) => {
    detach()
    const sequence = attachSequenceRef.current
    ticketedRef.current = options
    initTerminal()
    const term = termRef.current
    let socket: WebSocket | undefined
    if (term) {
      void Promise.resolve().then(options.fetchTicket).then(({ token }) => {
        if (termRef.current !== term || attachSequenceRef.current !== sequence) return
        socket = connect(term, options.url, token, true, options)
      }).catch((error: unknown) => {
        if (attachSequenceRef.current !== sequence) return
        const status = error instanceof ApiHttpError ? error.status : 0
        options.onClose(status === 401 ? 4401 : status === 403 ? 4403 : status === 404 ? 4404 : 0, '')
      })
    }

    return {
      sendControl(message: TerminalControl) {
        if (!socket || wsRef.current !== socket || socket.readyState !== WebSocket.OPEN) return false
        if (message.type === 'mode' && message.readOnly === true) setSocketReadOnly(true)
        socket.send(JSON.stringify(message))
        return true
      },
      detach() {
        if (attachSequenceRef.current === sequence) detach()
      },
    }
  }, [connect, detach, initTerminal, setSocketReadOnly])

  const focusTerminal = useCallback(() => {
    termRef.current?.focus()
  }, [])

  // Observe the stable wrapper element (not the xterm container) to avoid feedback loops
  useEffect(() => {
    const wrapper = wrapperRef.current
    if (!wrapper) return

    let rafId: number | null = null
    const observer = new ResizeObserver(() => {
      if (rafId) cancelAnimationFrame(rafId)
      rafId = requestAnimationFrame(() => {
        if (!fitAddonRef.current || ticketedRef.current?.noResize) return
        fitAddonRef.current.fit()
        // Sync new dimensions to backend
        const dims = fitAddonRef.current.proposeDimensions()
        if (dims && wsRef.current?.readyState === WebSocket.OPEN) {
          wsRef.current.send(JSON.stringify({ type: 'resize', cols: dims.cols, rows: dims.rows }))
        }
      })
    })
    observer.observe(wrapper)
    return () => {
      observer.disconnect()
      if (rafId) cancelAnimationFrame(rafId)
    }
  }, [wrapperRef])

  useEffect(() => {
    return () => {
      attachSequenceRef.current += 1
      clearLeaderTimeout()
      if (leaderArmedRef.current) {
        leaderArmedRef.current = false
        notifyLeaderState(false)
      }
      wsRef.current?.close()
      wsRef.current = null
      ticketedRef.current = null
      termRef.current?.dispose()
      termRef.current = null
      fitAddonRef.current = null
    }
  }, [clearLeaderTimeout, notifyLeaderState])

  return { connected, readOnly, setReadOnly, attach, attachTo, detach, focusTerminal }
}
