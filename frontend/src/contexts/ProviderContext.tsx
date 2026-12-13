import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useProviders } from '@/hooks/useProviders'
import type { AgentProviderId, AgentProviderStatus, ProviderInstallationSearch } from '@/types/providers'
import { migrateBrowserStorage, PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'

interface ProviderContextValue {
  providers: AgentProviderStatus[]
  installationSearch?: ProviderInstallationSearch
  loading: boolean
  error: string | null
  selectedProviderId: AgentProviderId
  selectedProvider: AgentProviderStatus | null
  setSelectedProviderId: (providerId: AgentProviderId) => void
  refreshProviders: () => void
}

const DEFAULT_PROVIDER: AgentProviderId = 'claude-code'
const STORAGE_KEY = PRODUCT_STORAGE_KEYS.provider

const ProviderContext = createContext<ProviderContextValue | undefined>(undefined)

function readStoredProvider(): AgentProviderId {
  migrateBrowserStorage()
  let stored: string | null = null
  try {
    stored = window.localStorage.getItem(STORAGE_KEY)
  } catch { /* Storage can be unavailable: start with the default harness. */ }
  return stored === 'codex-cli'
    || stored === 'claude-code'
    || stored === 'copilot-cli'
    || stored === 'opencode-cli'
    || stored === 'pi-cli'
    || stored === 'muse-cli'
    || stored === 'omp-cli'
    || stored === 'antigravity-cli'
    ? stored
    : DEFAULT_PROVIDER
}

export function ProviderProvider({ children }: { children: ReactNode }) {
  const { providers, installationSearch, loading, error, refresh } = useProviders()
  const [selectedProviderId, setSelectedProviderIdState] = useState<AgentProviderId>(readStoredProvider)

  useEffect(() => {
    if (providers.length === 0) return

    const selectedExists = providers.some((provider) => provider.id === selectedProviderId)
    if (!selectedExists) queueMicrotask(() => setSelectedProviderIdState(DEFAULT_PROVIDER))
  }, [providers, selectedProviderId])

  const setSelectedProviderId = useCallback((providerId: AgentProviderId) => {
    try {
      window.localStorage.setItem(STORAGE_KEY, providerId)
    } catch { /* Storage can be unavailable: the choice then lasts for this page only. */ }
    setSelectedProviderIdState(providerId)
  }, [])

  const selectedProvider = useMemo(
    () => providers.find((provider) => provider.id === selectedProviderId) ?? null,
    [providers, selectedProviderId],
  )

  const value = useMemo<ProviderContextValue>(() => ({
    providers,
    installationSearch,
    loading,
    error,
    selectedProviderId,
    selectedProvider,
    setSelectedProviderId,
    refreshProviders: refresh,
  }), [providers, installationSearch, loading, error, selectedProviderId, selectedProvider, setSelectedProviderId, refresh])

  return (
    <ProviderContext.Provider value={value}>
      {children}
    </ProviderContext.Provider>
  )
}

// For screens that work without the provider.
// eslint-disable-next-line react-refresh/only-export-components
export function useOptionalProviderContext() {
  return useContext(ProviderContext)
}

// Context consumers share this hook with the provider and route scope.
// eslint-disable-next-line react-refresh/only-export-components
export function useProviderContext() {
  const context = useContext(ProviderContext)
  if (!context) {
    throw new Error('useProviderContext must be used within ProviderProvider')
  }
  return context
}

export function NativeProviderScope({ providerId, onSelect, children }: { providerId: AgentProviderId; onSelect: (id: AgentProviderId) => void; children: ReactNode }) {
  const parent = useProviderContext()
  const value = { ...parent, selectedProviderId: providerId, selectedProvider: parent.providers.find(p => p.id === providerId) ?? null, setSelectedProviderId: onSelect }
  return <ProviderContext.Provider value={value}>{children}</ProviderContext.Provider>
}
