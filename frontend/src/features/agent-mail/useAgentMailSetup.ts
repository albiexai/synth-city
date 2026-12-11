import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'
import { useAdminReadAccess } from '@/features/auth/usePermissions'
import { toast } from 'sonner'
import { ApiHttpError, keyWasRefused } from '@/lib/api'
import { type DirectorCredential, storedCredential } from '@/lib/authHeaders'
import { clearOperatorToken, getOperatorToken } from '@/features/agent-teams/operatorAuth'
import { useOperatorTokenFlow } from '@/features/agent-teams/useOperatorTokenFlow'
import type { AgentMailInstallStatus, AgentMailSnippets } from '@/types/agentMail'
import {
  applyClaudeCodeAgentMailInstall,
  applyCodexAgentMailInstall,
  applyCopilotAgentMailInstall,
  applyOpenCodeAgentMailInstall,
  applyMuseAgentMailInstall,
  applyAntigravityAgentMailInstall,
  fetchAgentMailAuthenticationStatus,
  fetchAgentMailInstallStatus,
  fetchAgentMailSnippets,
  uninstallClaudeCodeAgentMail,
  uninstallCodexAgentMail,
  uninstallCopilotAgentMail,
  uninstallOpenCodeAgentMail,
  uninstallMuseAgentMail,
  uninstallAntigravityAgentMail,
} from './api'
import { isCompleteInstallStatus, type MailActionHarness, type MailActionMode } from './mailSetup'

// The calls and the toast texts moved unchanged from the Install tab.
const ACTIONS: Record<MailActionHarness, Record<MailActionMode, { run: () => Promise<AgentMailInstallStatus>; label: string }>> = {
  'claude-code': {
    setup: { run: applyClaudeCodeAgentMailInstall, label: 'Claude Code install updated' },
    remove: { run: uninstallClaudeCodeAgentMail, label: 'Claude Code install removed' },
  },
  'codex-cli': {
    setup: { run: applyCodexAgentMailInstall, label: 'Codex MCP install updated' },
    remove: { run: uninstallCodexAgentMail, label: 'Codex MCP install removed' },
  },
  'copilot-cli': {
    setup: { run: applyCopilotAgentMailInstall, label: 'GitHub Copilot CLI install updated' },
    remove: { run: uninstallCopilotAgentMail, label: 'GitHub Copilot CLI install removed' },
  },
  'opencode-cli': {
    setup: { run: applyOpenCodeAgentMailInstall, label: 'OpenCode CLI install updated' },
    remove: { run: uninstallOpenCodeAgentMail, label: 'OpenCode CLI install removed' },
  },
  'muse-cli': {
    setup: { run: applyMuseAgentMailInstall, label: 'Muse Code install updated' },
    remove: { run: uninstallMuseAgentMail, label: 'Muse Code install removed' },
  },
  'antigravity-cli': {
    setup: { run: applyAntigravityAgentMailInstall, label: 'Antigravity CLI install updated' },
    remove: { run: uninstallAntigravityAgentMail, label: 'Antigravity CLI install removed' },
  },
}

/** Public key discovery runs once before reads and refreshes after a 401. */
export function useAgentMailAuthenticationStatus() {
  const knownMode = useRef<boolean | null>(null)
  const pendingMode = useRef<Promise<boolean> | null>(null)
  const [directorKeyConfigured, setDirectorKeyConfigured] = useState<boolean | null>(null)
  const requiresDirectorKey = useCallback(() => knownMode.current !== false, [])
  const readAuthenticationStatus = useCallback(async (refresh = false): Promise<boolean> => {
    if (!refresh && knownMode.current !== null) return knownMode.current
    if (pendingMode.current) return pendingMode.current
    const pending = fetchAgentMailAuthenticationStatus().then((status) => {
      if (typeof status.director_key_configured !== 'boolean') throw new Error('Mail authentication status is unavailable.')
      knownMode.current = status.director_key_configured
      setDirectorKeyConfigured(status.director_key_configured)
      return status.director_key_configured
    }).finally(() => { pendingMode.current = null })
    pendingMode.current = pending
    return pending
  }, [])
  return { directorKeyConfigured, requiresDirectorKey, readAuthenticationStatus }
}

/** The Agent Mail install status, the fallback snippets on demand, and the Set up and Remove actions. */
export function useAgentMailSetup() {
  const { allowed, isAllowed, assertAllowed } = useTeamAction('settings')
  const canRead = useAdminReadAccess()
  const mayRead = useRef(canRead)
  useLayoutEffect(() => { mayRead.current = canRead }, [canRead])
  const { directorKeyConfigured, requiresDirectorKey, readAuthenticationStatus } = useAgentMailAuthenticationStatus()
  const { directorCredential, requestToken, tokenDialog } = useOperatorTokenFlow('to set up Agent Mail')
  const usesSession = directorCredential?.kind === 'session'
  const protectedReadsBlocked = useRef(false)
  const refusedKey = useRef<string | null>(null)
  // #2089 (R1): whether the refused read showed the stored key itself was refused. A refused session never clears the key.
  const refusedKeyRejected = useRef(false)
  const loadPromise = useRef<Promise<void> | null>(null)
  const [needsKey, setNeedsKey] = useState(() => !storedCredential())
  const [status, setStatus] = useState<AgentMailInstallStatus | null>(null)
  const [snippets, setSnippets] = useState<AgentMailSnippets | null>(null)
  const [loading, setLoading] = useState(true)

  // `key` is the stored key when the read began; `sent` is the credential the read carried (the session first).
  const stopRefusedReads = useCallback(async (error: unknown, key: string | null, sent: DirectorCredential | null, preserveStatus = false) => {
    if (error instanceof ApiHttpError && (error.status === 401 || error.status === 403 || error.status === 503)) {
      protectedReadsBlocked.current = true
      refusedKey.current = key
      refusedKeyRejected.current = keyWasRefused(error, sent)
      setNeedsKey(true)
      if (!preserveStatus) {
        setStatus(null)
        setSnippets(null)
      }
      // #2214 (R4): a refused session is answered by signing in again (the central handler sends this tab to the sign-in
      // page), never by the Director key prompt; the stored key is kept.
      if (error.status === 401 && sent?.kind === 'session') {
        setNeedsKey(false)
        return
      }
      if (error.status === 401) {
        if (refusedKeyRejected.current && getOperatorToken() === key) clearOperatorToken()
        try { await readAuthenticationStatus(true) } catch { /* Keep protected reads stopped. */ }
      }
      setNeedsKey(requiresDirectorKey())
    }
  }, [readAuthenticationStatus, requiresDirectorKey])

  const load = useCallback(async (deliberate = false) => {
    if (!isAllowed()) return
    if (loadPromise.current) return loadPromise.current
    setLoading(true)
    const pending = Promise.resolve().then(async () => {
      let key: string | null = null
      let sent: DirectorCredential | null = null
      try {
        const configured = await readAuthenticationStatus()
        if (!isAllowed() || !mayRead.current) return
        key = getOperatorToken()
        sent = storedCredential()
        if ((configured && !sent) || (protectedReadsBlocked.current && key === refusedKey.current && (configured || !deliberate))) {
          setNeedsKey(configured)
          return
        }
        protectedReadsBlocked.current = false
        const next = await fetchAgentMailInstallStatus()
        if (isAllowed()) setStatus(isCompleteInstallStatus(next) ? next : null)
        setNeedsKey(false)
      } catch (error) {
        await stopRefusedReads(error, key, sent)
        toast.error(error instanceof Error ? error.message : 'Failed to load install status')
      } finally {
        setLoading(false)
        loadPromise.current = null
      }
    })
    loadPromise.current = pending
    return pending
  }, [isAllowed, readAuthenticationStatus, stopRefusedReads])

  const enterKey = useCallback(async () => {
    if (!isAllowed()) return
    if (!await readAuthenticationStatus()) { await load(true); return }
    if (!isAllowed()) return
    if (protectedReadsBlocked.current && refusedKeyRejected.current && getOperatorToken() === refusedKey.current) clearOperatorToken()
    const token = await requestToken(protectedReadsBlocked.current
      ? 'The Director key was rejected. Enter a valid key to retry.' : null)
    if (!token) return
    await load()
  }, [isAllowed, load, requestToken, readAuthenticationStatus])

  useEffect(() => {
    let cancelled = false
    queueMicrotask(() => {
      if (!cancelled) void load()
    })
    return () => {
      cancelled = true
    }
  }, [canRead, load])

  const loadSnippets = useCallback(async () => {
    const key = getOperatorToken()
    const sent = storedCredential()
    if (!canRead || !isAllowed() || snippets || (!sent && requiresDirectorKey()) || needsKey || protectedReadsBlocked.current) return
    try {
      const current = await fetchAgentMailSnippets()
      if (isAllowed()) setSnippets(current)
    } catch (error) {
      await stopRefusedReads(error, key, sent)
      toast.error(error instanceof Error ? error.message : 'Failed to load the fallback snippets')
    }
  }, [canRead, isAllowed, snippets, needsKey, requiresDirectorKey, stopRefusedReads])

  const run = useCallback(async (harness: MailActionHarness, mode: MailActionMode) => {
    assertAllowed()
    const action = ACTIONS[harness][mode]
    const key = getOperatorToken()
    const sent = storedCredential()
    try {
      const next = await action.run()
      setStatus(isCompleteInstallStatus(next) ? next : null)
      await load()
      toast.success(action.label)
    } catch (error) {
      if (error instanceof ApiHttpError && (error.status === 401 || error.status === 403)) {
        await stopRefusedReads(error, key, sent, true)
      }
      toast.error(error instanceof Error ? error.message : 'Install action failed')
      throw error
    }
  }, [assertAllowed, load, stopRefusedReads])

  return {
    status: allowed && canRead ? status : null,
    snippets: allowed && canRead ? snippets : null,
    loading, needsKey: needsKey && !usesSession, recommendKey: !usesSession && directorKeyConfigured === false,
    enterKey, tokenDialog: allowed ? tokenDialog : null, reload: load, loadSnippets, run,
  }
}

export type AgentMailSetup = ReturnType<typeof useAgentMailSetup>
