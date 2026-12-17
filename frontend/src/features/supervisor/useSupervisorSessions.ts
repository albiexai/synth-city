import { useCallback, useEffect, useRef, useState } from 'react'
import { getSupervisorSession, listSupervisorSessions } from './api'
import type { SupervisorSession } from './types'

export const POLL_MS = 5000
export const ACTIVE_STATES = ['starting', 'running', 'stopping']

export interface SupervisorSessions {
  rows: SupervisorSession[]
  /** The newest session you own, or null. */
  own: SupervisorSession | null
  /** Sessions you may watch but do not own. */
  watchable: SupervisorSession[]
  /** Whether the own running Supervisor waits for input (read from the detail route). */
  waiting: boolean
  loaded: boolean
  error: unknown
  refresh: () => Promise<void>
}

/** The two groups of the page: the newest owned session first, then the ones you may only watch. */
export function groupSessions(rows: SupervisorSession[]): { own: SupervisorSession | null; watchable: SupervisorSession[] } {
  const owned = rows.filter((row) => row.my_role === 'type').sort((a, b) => b.id - a.id)
  return { own: owned[0] ?? null, watchable: rows.filter((row) => row.my_role !== 'type') }
}

/** Reads the sessions every 5 s while the tab is visible, and again after any action (`refresh`). */
export function useSupervisorSessions(enabled: boolean): SupervisorSessions {
  const [rows, setRows] = useState<SupervisorSession[]>([])
  const [waiting, setWaiting] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  // Reads can finish out of order. Each one gets a number, and an answer older than one already shown is dropped, so a
  // slow poll never puts back what a later read (for example after Stop) already replaced.
  const started = useRef(0)
  const shown = useRef(0)

  const refresh = useCallback(async () => {
    const mine = ++started.current
    try {
      const next = await listSupervisorSessions()
      const own = groupSessions(next).own
      // The list has no waiting-for-input fact. Only the detail route of a running session has it.
      const detail = own?.state === 'running' ? await getSupervisorSession(own.id).catch(() => null) : null
      if (!alive.current || mine < shown.current) return
      shown.current = mine
      setRows(next)
      setWaiting(detail?.waiting_input != null)
      setError(null)
    } catch (failure) {
      if (alive.current && mine > shown.current) { shown.current = mine; setError(failure) }
    } finally {
      if (alive.current) setLoaded(true)
    }
  }, [])

  useEffect(() => {
    if (!enabled) return undefined
    const first = window.setTimeout(() => void refresh(), 0)
    const timer = window.setInterval(() => { if (!document.hidden) void refresh() }, POLL_MS)
    const visible = () => { if (!document.hidden) void refresh() }
    document.addEventListener('visibilitychange', visible)
    return () => { window.clearTimeout(first); window.clearInterval(timer); document.removeEventListener('visibilitychange', visible) }
  }, [enabled, refresh])

  return { ...groupSessions(rows), rows, waiting, loaded, error, refresh }
}
