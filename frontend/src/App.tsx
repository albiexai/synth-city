import type { ReactNode } from 'react'
import { BrowserRouter, Routes, Route, Navigate, useLocation, useParams } from 'react-router-dom'
import { Toaster } from 'sonner'
import { ProjectProvider } from './contexts/ProjectContext'
import { ProviderProvider } from './contexts/ProviderContext'
import { MainLayout } from './components/layout/MainLayout'
import { ProjectsPage } from './features/projects/ProjectsPage'
import { NativeRoute } from './features/native-settings/NativeRoute'
import { LegacyNativeRedirect } from './features/native-settings/LegacyNativeRedirect'
import { HarnessesPage } from './features/harnesses/HarnessesPage'
import { OverviewPage } from './features/factory/pages/OverviewPage'
import { WorkPage } from './features/factory/pages/WorkPage'
import { WorkDetailPage } from './features/factory/pages/WorkDetailPage'
import { RepositoriesPage } from './features/factory/pages/RepositoriesPage'
import { RepositoryPage } from './features/factory/pages/RepositoryPage'
import { BridgeEntry, MailEntry } from './features/factory/ContextPages'
import { ExternalActorsPage } from './features/agent-mail/ExternalActorsPage'
import { AgentTeamsPage } from './features/agent-teams/AgentTeamsPage'
import { RepositorySetupPage } from './features/factory/RepositorySetupPage'
import { AuditMetricsPage } from './features/factory/AuditMetricsPanel'
import { AuditAlias, InsightsIndexRedirect, InsightsPage } from './features/factory/InsightsPage'
import { RetrospectivesList } from './features/factory/RetrospectivesList'
import { CampaignPage } from './features/factory/pages/CampaignPage'
import { CampaignCIPage } from './features/factory/pages/CampaignCIPage'
import { InstallationPage } from './features/installation/InstallationPage'
import { SupervisorPage } from './features/supervisor/SupervisorPage'
import { NotFoundPage } from './components/shared/NotFoundPage'
import { SignInPage, UnlessBlocked } from './features/auth/SignInPage'
import { AuthCallbackPage } from './features/auth/AuthCallbackPage'
import { useAuthState, useSessionGate, useSharedSessionPending } from './features/auth/useSession'
import { PermissionsProvider } from './features/auth/usePermissions'
import { UsersPage } from './features/users/UsersPage'
import { HostPage } from './features/host/HostPage'
import { HostSettingsPage } from './features/host/HostSettingsPage'

function HarnessSummaryAlias() { const { providerId } = useParams(); const { search, hash } = useLocation(); return <Navigate replace to={`/harnesses/${encodeURIComponent(providerId ?? '')}${search}${hash}`} /> }
function TeamsAlias() { const { search, hash } = useLocation(); return <Navigate replace to={`/teams${search}${hash}`} /> }

// #2088: reads /auth/status and sends a person without a credential to /sign-in.
function SessionGate() { useSessionGate(); return null }
// #2643: the pages, once it is known whose requests they send. The sign-in pages do not wait.
function Pages() { return useSharedSessionPending() ? null : <MainLayout /> }

// #3301: a controller older than v4.7 can say that sign-in is off. These pages have no mode for that.
function CurrentController({ children }: { children: ReactNode }) {
  const { status } = useAuthState()
  if (status && !status.signin_enabled) return <p role="alert" className="p-6">This controller is older than this page. Reload.</p>
  return children
}

function App() {
  return (
    <UnlessBlocked>
    <BrowserRouter>
      {/* #2220 (R3): one place that says what this tab may do; it gates nothing yet. */}
      <PermissionsProvider>
      <CurrentController>
      <ProjectProvider>
        <ProviderProvider>

            <Toaster richColors position="top-right" />
            <SessionGate />
            <Routes>
              <Route path="sign-in" element={<SignInPage />} />
              <Route path="auth/callback" element={<AuthCallbackPage />} />
              <Route path="/" element={<Pages />}>
                <Route index element={<OverviewPage />} />
                <Route path="work" element={<WorkPage />} />
                <Route path="audit" element={<AuditAlias />} />
                <Route path="insights" element={<InsightsPage />}>
                  <Route index element={<InsightsIndexRedirect />} />
                  <Route path="retrospectives" element={<RetrospectivesList />} />
                  <Route path="retrospectives/:campaignId" element={<CampaignPage />} />
                  <Route path="retrospectives/:campaignId/ci" element={<CampaignCIPage />} />
                  <Route path="audit" element={<AuditMetricsPage />} />
                </Route>
                <Route path="installation" element={<InstallationPage />} />
                <Route path="host" element={<HostPage />} />
                <Route path="host/settings" element={<HostSettingsPage />} />
                <Route path="supervisor" element={<SupervisorPage />} />
                <Route path="users" element={<UsersPage />} />
                <Route path="work/:workItemId" element={<WorkDetailPage />} />
                <Route path="repositories" element={<RepositoriesPage />} />
                <Route path="repositories/new" element={<RepositorySetupPage />} />
                <Route path="repositories/:scopeId" element={<RepositoryPage />} />
                <Route path="harnesses" element={<HarnessesPage />} />
                <Route path="harnesses/:providerId" element={<HarnessesPage />} />
                <Route path="harnesses/:providerId/summary" element={<HarnessSummaryAlias />} />
                <Route path="harnesses/:providerId/:surface" element={<NativeRoute />} />
                <Route path="harnesses/:providerId/plans/:filename" element={<NativeRoute surface="plans" detail="plan" />} />
                <Route path="harnesses/:providerId/sessions/:projectFolder/:sessionId" element={<NativeRoute surface="sessions" detail="session" />} />
                <Route path="teams" element={<AgentTeamsPage />} />
                <Route path="teams/:teamId" element={<AgentTeamsPage />} />
                <Route path="config" element={<LegacyNativeRedirect />} />
                <Route path="mcp" element={<LegacyNativeRedirect />} />
                <Route path="commands" element={<LegacyNativeRedirect />} />
                <Route path="plugins" element={<LegacyNativeRedirect />} />
                <Route path="hooks" element={<LegacyNativeRedirect />} />
                <Route path="permissions" element={<LegacyNativeRedirect />} />
                <Route path="agents" element={<LegacyNativeRedirect />} />
                <Route path="skills" element={<LegacyNativeRedirect />} />
                <Route path="memory" element={<LegacyNativeRedirect />} />
                <Route path="projects" element={<Navigate replace to="/harnesses/folders" />} />
                <Route path="harnesses/folders" element={<ProjectsPage />} />
                <Route path="backup" element={<LegacyNativeRedirect />} />
                <Route path="output-styles" element={<LegacyNativeRedirect />} />
                <Route path="statusline" element={<LegacyNativeRedirect />} />
                <Route path="sessions/:projectFolder/:sessionId" element={<LegacyNativeRedirect />} />
                <Route path="sessions" element={<LegacyNativeRedirect />} />
                <Route path="agent-bridge" element={<BridgeEntry />} />
                <Route path="cc-bridge" element={<BridgeEntry />} />
                <Route path="agent-mail" element={<MailEntry />} />
                <Route path="agent-mail/external-actors" element={<ExternalActorsPage />} />
                <Route path="agent-teams" element={<TeamsAlias />} />
                <Route path="plans/:filename" element={<LegacyNativeRedirect />} />
                <Route path="plans" element={<LegacyNativeRedirect />} />
                <Route path="context" element={<LegacyNativeRedirect />} />
                <Route path="usage" element={<LegacyNativeRedirect />} />
                <Route path="*" element={<NotFoundPage />} />
              </Route>
            </Routes>

        </ProviderProvider>
      </ProjectProvider>
      </CurrentController>
      </PermissionsProvider>
    </BrowserRouter>
    </UnlessBlocked>
  )
}

export default App
