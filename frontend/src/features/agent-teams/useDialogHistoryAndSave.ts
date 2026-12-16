import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

export type HistoryState = 'loading' | 'ready' | 'failed'
type DialogError = { source: 'history' | 'save'; message: string }

export function mergeHistoryEntries<Entry>(
  current: Entry[],
  additions: Entry[],
  id: (entry: Entry) => number,
): Entry[] {
  const seen = new Set(current.map(id))
  const entries = [...current]
  for (const entry of additions) {
    const key = id(entry)
    if (seen.has(key)) continue
    seen.add(key)
    entries.push(entry)
  }
  return entries
}

const alwaysAllowed = () => true
const unknownError = (error: unknown) => error instanceof Error ? error.message : 'unknown error'

/** Owns the requests and local state for a single opening of a settings dialog. */
export function useDialogHistoryAndSave<Entry, Page extends { entries: Entry[]; next: number | null }>({
  readPage,
  entryId,
  canRead = true,
  canStillRead = alwaysAllowed,
  readErrorTitle = 'Could not read the history',
  describeError = unknownError,
  clearErrorOnRead = false,
}: {
  readPage: (cursor?: number) => Promise<Page>
  entryId: (entry: Entry) => number
  canRead?: boolean
  canStillRead?: () => boolean
  readErrorTitle?: string
  describeError?: (error: unknown) => string
  clearErrorOnRead?: boolean
}) {
  const [history, setHistory] = useState<{ page: Page; entries: Entry[] }>()
  const [historyState, setHistoryState] = useState<HistoryState>('loading')
  const [error, setDialogError] = useState<DialogError | null>(null)
  const setError = useCallback((message: string | null) => {
    setDialogError(message === null ? null : { source: 'save', message })
  }, [])
  const [saving, setSaving] = useState(false)
  const lifetime = useRef<symbol | null>(null)
  const savePending = useRef(false)
  const historyRequests = useRef(new Map<number | undefined, symbol>())

  useLayoutEffect(() => {
    lifetime.current = Symbol()
    return () => {
      lifetime.current = null
      savePending.current = false
    }
  }, [])

  const loadHistory = useCallback(async (cursor?: number) => {
    const owner = lifetime.current
    if (!owner || !canStillRead()) return
    const requests = historyRequests.current
    if (cursor === undefined) {
      requests.clear()
    } else if (requests.has(undefined) || requests.has(cursor)) {
      // The visible cursor belongs to the previous first page until the new one arrives.
      return
    }
    const request = Symbol()
    requests.set(cursor, request)
    const isCurrent = () => owner === lifetime.current && requests.get(cursor) === request && canStillRead()
    try {
      const page = await readPage(cursor)
      if (!isCurrent()) return
      setHistory((previous) => ({
        page,
        entries: mergeHistoryEntries(cursor === undefined ? [] : previous?.entries ?? [], page.entries, entryId),
      }))
      setHistoryState('ready')
      setDialogError((current) => clearErrorOnRead || current?.source === 'history' ? null : current)
    } catch (failure) {
      if (!isCurrent()) return
      if (cursor === undefined) setHistoryState('failed')
      const message = `${readErrorTitle}: ${describeError(failure)}`
      setDialogError((current) => current?.source === 'save' ? current : { source: 'history', message })
    } finally {
      if (requests.get(cursor) === request) requests.delete(cursor)
    }
  }, [canStillRead, clearErrorOnRead, describeError, entryId, readErrorTitle, readPage])

  useEffect(() => {
    const requests = historyRequests.current
    if (canRead) void loadHistory()
    return () => requests.clear()
  }, [canRead, loadHistory])

  async function runSave(save: (isCurrent: () => boolean) => Promise<void>) {
    const owner = lifetime.current
    if (!owner || savePending.current) return
    const isCurrent = () => lifetime.current === owner
    savePending.current = true
    setSaving(true)
    try {
      await save(isCurrent)
    } finally {
      if (isCurrent()) {
        savePending.current = false
        setSaving(false)
      }
    }
  }

  return { history, historyState, error: error?.message ?? null, setError, saving, loadHistory, runSave }
}
