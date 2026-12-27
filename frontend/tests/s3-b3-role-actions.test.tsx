import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { Toaster, toast } from 'sonner'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentMailPage } from '@/features/agent-mail/AgentMailPage'
import { actorFetch, resetActorToken } from '@/features/agent-mail/actorAuth'
import { ExternalActorsPage } from '@/features/agent-mail/ExternalActorsPage'
import { ThreadDialog } from '@/features/agent-mail/ThreadDialog'
import { registerExternalActor } from '@/features/agent-mail/api'
import { HarnessMailSetup } from '@/features/agent-mail/HarnessMailSetup'
import { useAgentMailSetup } from '@/features/agent-mail/useAgentMailSetup'
import { setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'
import { PermissionsProvider } from '@/features/auth/usePermissions'
import { refreshAuth, resetAuthState } from '@/features/auth/useSession'
import { KillSessionDialog } from '@/features/cc-bridge/KillSessionDialog'
import { SessionCard } from '@/features/cc-bridge/SessionCard'
import type { CCSession } from '@/features/cc-bridge/types'
import { ProtectedRemedies } from '@/features/factory/components/ProtectedRemedies'
import { RepositorySetupPage } from '@/features/factory/RepositorySetupPage'
import { RepositoryWorkspaces } from '@/features/factory/components/RepositoryWorkspaces'
import { CampaignStart } from '@/features/factory/components/campaign/CampaignStart'
import { CampaignAdjustStart } from '@/features/factory/components/campaign/CampaignAdjustStart'
import { CampaignFinish } from '@/features/factory/components/campaign/CampaignFinish'
import { FreezeNow } from '@/features/factory/components/campaign/CampaignFinishing'
import { CampaignPaceSummary } from '@/features/factory/components/campaign/CampaignPaceSummary'
import { CampaignRecompute } from '@/features/factory/components/campaign/CampaignRecompute'
import { endSession, resetRequestTracking } from '@/lib/api'
import { clearUserSession, CREDENTIAL_HEADERS, setUserSession } from '@/lib/authHeaders'
import { PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'
import type { MailMemberResponse, MailMessageResponse } from '@/types/agentMail'
import type { WorkProjection } from '@/types/factory'
import { fixtureFetch, jsonResponse } from './helpers/factory'

vi.mock('@/features/auth/usePermissions', async (original) => (await import('./helpers/allowOutsideProvider')).allowOutsideProvider(await original()))

const SESSION = 'synthetic-signed-in-user'
const ADMIN_NOTICE = 'Only an admin can do this.'
const TEAM_NOTICE = 'You are not a Director of this team.'
const MAIL_NOTICE = 'You can address agents only on teams you direct.'
const WORKSPACE = 'agent-teams/github-scopes/3/workspaces/readiness'
const START = 'agent-teams/1/campaign/start'
const FINISH = 'agent-teams/campaigns/12/finish'
const STARTED = '2026-01-03T00:00:00Z'
const TEAMS = [{ id: 1, name: 'One' }, { id: 2, name: 'Two' }]

const member = (id: number, name: string, team: number) => ({
  id, display_name: name, participant_kind: 'team_slot', team_preset_id: team, team_preset_name: TEAMS[team - 1].name,
  repo_id: 'fixtures/shared', repo_name: 'shared', repo_path: '/fixture', status: 'connected', can_nudge: true,
  unread_count: 1, pending_count: 0, unseen_pending_count: 0, stale_pending_count: 0, sessions: [],
}) as MailMemberResponse
const MEMBERS = [member(10, 'Own agent', 1), member(20, 'Foreign agent', 2)]
const browserMethods = ['hasPointerCapture', 'scrollIntoView'] as const
const originals = browserMethods.map(name => Object.getOwnPropertyDescriptor(HTMLElement.prototype, name))
const thread = (recipient: number): MailMessageResponse => ({
  id: recipient, kind: 'message', sender_type: 'external_actor', sender_actor_id: 44, sender_name: 'Browser',
  recipient_member_id: recipient, audience_type: 'member', audience_id: String(recipient),
  subject: 'Fixture discussion', body_markdown: 'Fixture Mail body',
  is_stale: false, created_at: STARTED,
})

beforeEach(() => {
  sessionStorage.clear()
  resetActorToken()
  resetAuthState()
  resetRequestTracking()
  Object.defineProperty(HTMLElement.prototype, 'hasPointerCapture', { configurable: true, value: () => false })
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: () => {} })
})
afterEach(() => {
  cleanup()
  sessionStorage.clear()
  resetAuthState()
  vi.unstubAllGlobals()
  browserMethods.forEach((name, index) => {
    const original = originals[index]
    if (original) Object.defineProperty(HTMLElement.prototype, name, original)
    else Reflect.deleteProperty(HTMLElement.prototype, name)
  })
})

function renderPage(page: ReactNode) {
  return render(<MemoryRouter><PermissionsProvider>{page}</PermissionsProvider></MemoryRouter>)
}

async function authenticate(
  role: 'admin' | 'member', directed: number[], handlers: Parameters<typeof fixtureFetch>[0], status: object = {},
) {
  const identity = { role, directed }
  const served = fixtureFetch((path, query, options) => {
    if (path === 'auth/status') return jsonResponse({ signin_enabled: true, device_flow_enabled: false, ...status })
    if (path === 'auth/me') return jsonResponse({
      user_id: 1, github_login: 'fixture', display_name: 'Fixture',
      role: identity.role, credential: 'session', directed_preset_ids: identity.directed,
    })
    return handlers(path, query, options)
  })
  setUserSession(SESSION)
  await refreshAuth()
  return {
    ...served,
    changeRole: (role: 'admin' | 'member', directed: number[]) => act(async () => {
      Object.assign(identity, { role, directed })
      await refreshAuth()
    }),
  }
}

async function activate(button: HTMLElement) {
  button.focus()
  await userEvent.keyboard('{Enter}')
  fireEvent.click(button)
  await act(async () => {})
}

function HarnessSetup() {
  const setup = useAgentMailSetup()
  return <HarnessMailSetup providerId="codex-cli" harnessInstalled setup={setup} />
}

function SnapshotActions() {
  const action = useTeamAction('team_director', 1)
  return <>
    <CampaignRecompute campaignId={12} action={action} />
    <FreezeNow campaignId={12} views={[]} onRefresh={vi.fn()} action={action} />
    <CampaignPaceSummary campaignId={12} teamId={1} canAsk data={{ status: 'not_requested', author_role: null, pace_summary: null }}
      failed={false} onRefresh={vi.fn()} />
  </>
}

describe('S3-b3 role actions', () => {
  it('uses a keyless session for the team Director and discards an earlier admin view', async () => {
    let workspacePath: string | null = null
    const { fetch, requests, changeRole } = await authenticate('member', [2], (path) =>
      path === WORKSPACE ? jsonResponse({ scope_id: 3, workspaces: [{
        workspace_id: 8, path: workspacePath, state: 'free', reason: null, leased_issue_number: null,
      }], waiting_items: [] }) : jsonResponse({}, 404))
    setOperatorToken('synthetic-stored-key')
    renderPage(<RepositoryWorkspaces scopeId={3} presetId={1} />)

    const load = screen.getByRole('button', { name: 'Load workspace status' })
    expect(load).toHaveAttribute('aria-disabled', 'true')
    expect(load).toHaveAccessibleDescription(TEAM_NOTICE)
    await activate(load)
    expect(requests.some(request => request.path === WORKSPACE)).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()

    await changeRole('member', [1])
    fireEvent.click(load)
    expect(await screen.findByText('Workspace #8')).toBeVisible()
    const request = fetch.mock.calls.find(([url]) => String(url).endsWith(WORKSPACE))
    const headers = new Headers(request?.[1]?.headers)
    expect(headers.get('X-Synth-City-User-Session')).toBe(SESSION)
    expect(headers.has('X-Synth-City-Operator-Token')).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()

    await changeRole('admin', [])
    workspacePath = '/fixture/private-workspace'
    fireEvent.click(screen.getByRole('button', { name: 'Load workspace status' }))
    expect(await screen.findByText(workspacePath)).toBeVisible()
    await changeRole('member', [1])
    expect(screen.queryByText(workspacePath)).toBeNull()
    expect(screen.getByRole('button', { name: 'Load workspace status' })).not.toHaveAttribute('aria-disabled')
  })

  describe('workspace status while the access is not settled', () => {
    const LOAD = 'Load workspace status'
    const CHANGED = 'Your access changed or could not be checked. Load the workspace status again.'
    const PATH = '/fixture/private-workspace'

    /** A page whose status, identity and workspace reads each answer when the test says so. */
    function heldReads() {
      const waiting: Record<string, (response: Response) => void> = {}
      const { requests } = fixtureFetch(path => new Promise<Response>(resolve => { waiting[path] = resolve }))
      const answer = (path: string, body: object, status = 200) => act(async () => { waiting[path](jsonResponse(body, status)) })
      void refreshAuth() // the app's session gate starts this read
      renderPage(<RepositoryWorkspaces scopeId={3} presetId={1} />)
      return {
        refresh: () => act(async () => { void refreshAuth() }),
        status: (code = 200) => answer('auth/status', { signin_enabled: true, device_flow_enabled: false }, code),
        identity: (role: 'admin' | 'member', code = 200, directed = [1]) => answer('auth/me', {
          user_id: 1, github_login: 'fixture', display_name: 'Fixture', role, credential: 'session', directed_preset_ids: directed,
        }, code),
        workspaces: (path: string | null) => answer(WORKSPACE, { scope_id: 3, workspaces: [{
          workspace_id: 8, path, state: 'free', reason: null, leased_issue_number: null,
        }], waiting_items: [] }),
        reads: () => requests.filter(request => request.path === WORKSPACE).length,
      }
    }
    const click = () => activate(screen.getByRole('button', { name: LOAD }))
    const load = () => act(async () => { fireEvent.click(screen.getByRole('button', { name: LOAD })) })

    // invariant
    it('waits for the role, and then shows the result of one request', async () => {
      setUserSession(SESSION)
      const page = heldReads()
      await click()
      expect(page.reads()).toBe(0)
      expect(screen.getByRole('status')).toHaveTextContent('Checking your access…')
      await page.status()
      await click()
      expect(page.reads()).toBe(0)
      await page.identity('admin')
      expect(screen.queryByRole('status')).toBeNull()
      await load()
      await page.workspaces(PATH)
      expect(screen.getByText(PATH)).toBeVisible()
      expect(page.reads()).toBe(1)
    })

    // invariant
    it('waits with a stored key until the factory says whether sign-in is on', async () => {
      setOperatorToken('synthetic-stored-key')
      const page = heldReads()
      await click()
      expect(page.reads()).toBe(0)
      await page.status()
      await load()
      await page.workspaces(PATH)
      expect(screen.getByText(PATH)).toBeVisible()
    })

    // invariant
    it.each(['before', 'after'])('says what to do when a role that could not be read arrives %s the answer', async (order) => {
      setUserSession(SESSION)
      const page = heldReads()
      await page.status()
      await page.identity('admin', 500)
      await load()
      if (order === 'after') {
        await page.workspaces(null)
        expect(screen.getByText('Workspace #8')).toBeVisible()
      }
      await page.refresh()
      await page.status()
      await page.identity('admin')
      if (order === 'before') await page.workspaces(null)
      expect(screen.getByRole('alert')).toHaveTextContent(CHANGED)
      expect(screen.queryByText('Workspace #8')).toBeNull()
      expect(screen.getByRole('button', { name: LOAD })).toBeEnabled()
    })

    // invariant
    it('never shows an admin result to a person who is no longer an admin', async () => {
      setUserSession(SESSION)
      const page = heldReads()
      await page.status()
      await page.identity('admin')
      await load()
      await page.refresh()
      await page.status()
      await page.identity('member')
      await page.workspaces(PATH)
      expect(screen.queryByText(PATH)).toBeNull()
      expect(screen.queryByText('Workspace #8')).toBeNull()
      expect(screen.getByRole('alert')).toHaveTextContent(CHANGED)
      await load()
      expect(screen.queryByRole('alert')).toBeNull()
      await page.workspaces(null)
      expect(screen.getByText('Workspace #8')).toBeVisible()
    })

    // invariant
    it('says what to do after the person stops directing the team during the request, and directs it again', async () => {
      setUserSession(SESSION)
      const page = heldReads()
      await page.status()
      await page.identity('member')
      await load()
      await page.refresh()
      await page.status()
      await page.identity('member', 200, [])
      await page.workspaces(null)
      expect(screen.getByText(TEAM_NOTICE)).toBeVisible()
      expect(screen.queryByRole('alert')).toBeNull()
      expect(screen.queryByText('Workspace #8')).toBeNull()
      await page.refresh()
      await page.status()
      await page.identity('member')
      expect(screen.getByRole('alert')).toHaveTextContent(CHANGED)
      expect(screen.queryByText('Workspace #8')).toBeNull()
    })

    // invariant
    it('never shows the result of one admin to the next one', async () => {
      setUserSession(SESSION)
      const page = heldReads()
      await page.status()
      await page.identity('admin')
      await load()
      setUserSession('synthetic-next-user')
      await page.refresh()
      await page.status()
      await page.identity('admin')
      await page.workspaces(PATH)
      expect(screen.queryByText(PATH)).toBeNull()
      expect(screen.getByRole('alert')).toHaveTextContent(CHANGED)
    })

    // invariant
    it('does not keep the button waiting when the first status read fails', async () => {
      setUserSession(SESSION)
      const page = heldReads()
      expect(screen.getByRole('button', { name: LOAD })).toBeDisabled()
      await page.status(500)
      await load()
      await page.workspaces(null)
      expect(screen.getByText('Workspace #8')).toBeVisible()
    })
  })

  it('guards campaign start previews across teams and enables an admin after self-add refresh', async () => {
    const { requests, changeRole } = await authenticate('admin', [], (path) =>
      path === START ? jsonResponse({ selectors: ['milestone:Fixture'] }) : jsonResponse({}, 404))
    renderPage(<CampaignStart teams={TEAMS} onStarted={vi.fn()} onRefresh={vi.fn()} />)
    const start = screen.getByRole('button', { name: 'Start a campaign' })
    expect(start).toHaveAccessibleDescription(TEAM_NOTICE)
    expect(screen.getByRole('link', { name: 'Add yourself as a Director' })).toHaveAttribute('href', '/teams/1#directors')
    await activate(start)
    expect(requests.some(({ path }) => path === START)).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()

    await changeRole('admin', [1])
    await userEvent.selectOptions(screen.getByLabelText('Team to start'), '2')
    await activate(start)
    expect(requests.some(({ path }) => path.includes('/campaign/start'))).toBe(false)
    await userEvent.selectOptions(screen.getByLabelText('Team to start'), '1')
    fireEvent.click(start)
    expect(await screen.findByRole('dialog', { name: 'Start a campaign' })).toBeVisible()
    expect(requests.filter(({ path }) => path === START)).toHaveLength(1)
  })

  it('suppresses finish previews and start adjustments outside the current Director scope', async () => {
    const { requests, changeRole } = await authenticate('member', [2], (path) =>
      path === FINISH ? jsonResponse({ status: 'active', open_issues: [], design_blockers: [] }) : jsonResponse({}, 404))
    renderPage(<>
      <CampaignFinish teamId={1} campaignId={12} onRefresh={vi.fn()} />
      <CampaignAdjustStart teamId={1} startedAt={STARTED} onChanged={vi.fn()} />
    </>)
    for (const name of ['Finish campaign…', 'Adjust start']) {
      const button = screen.getByRole('button', { name })
      expect(button).toHaveAccessibleDescription(TEAM_NOTICE)
      await activate(button)
    }
    expect(requests.some(({ path }) => path === FINISH || path === START)).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.queryByRole('alertdialog')).toBeNull()

    await changeRole('member', [1])
    fireEvent.click(screen.getByRole('button', { name: 'Finish campaign…' }))
    const dialog = await screen.findByRole('alertdialog')
    await changeRole('member', [2])
    expect(dialog).not.toBeInTheDocument()
    expect(requests.filter(({ path }) => path === FINISH).map(({ method }) => method)).toEqual(['GET'])
  })

  it('blocks work recovery on a foreign team before confirmation or credential entry', async () => {
    const { requests } = await authenticate('member', [2], () => jsonResponse({}, 404))
    const work = {
      item: { id: 12, issue_number: 84 }, team: TEAMS[0],
      actions: [{ name: 'retry', state: 'eligible', required_actor: 'Director' }],
    } as WorkProjection
    renderPage(<ProtectedRemedies work={work} refresh={vi.fn()} />)
    const retry = screen.getByRole('button', { name: 'Retry issue' })
    expect(retry).toHaveAccessibleDescription(TEAM_NOTICE)
    await activate(retry)
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(requests.some(({ method }) => method === 'POST')).toBe(false)
  })

  it('guards freeze, recompute and pace actions for an undirected campaign', async () => {
    const { requests } = await authenticate('admin', [2], () => jsonResponse({}, 404))
    renderPage(<SnapshotActions />)
    for (const name of ['Freeze now…', 'Recompute…', 'Ask']) {
      const button = screen.getByRole('button', { name })
      expect(button).toHaveAttribute('aria-disabled', 'true')
      await activate(button)
    }
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(requests.some(({ method }) => method === 'POST')).toBe(false)
  })

  it('keeps the repository setup draft visible and skips the admin preflight for a member Director', async () => {
    const { requests } = await authenticate('member', [1], () => jsonResponse({ presets: [] }))
    renderPage(<RepositorySetupPage />)
    for (const [label, value] of [
      ['Repository owner', 'fixture'], ['Repository name', 'project'], ['Primary checkout path', '/fixture'],
      ['Dispatch label', 'ready'], ['Design label', 'design'], ['Base branch', 'origin/release/fixture'],
    ]) {
      fireEvent.change(screen.getByLabelText(new RegExp(`^${label}`, 'i')), { target: { value } })
    }
    const check = screen.getByRole('button', { name: 'Check access and labels' })
    expect(check).not.toBeDisabled()
    expect(check).toHaveAccessibleDescription(ADMIN_NOTICE)
    await activate(check)
    expect(requests.some(({ path }) => path === 'factory/setup-preflight')).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('suppresses automatic external-actor reads and prompts for members', async () => {
    const { requests } = await authenticate('member', [1], () => jsonResponse({}, 404))
    renderPage(<ExternalActorsPage />)
    const load = screen.getByRole('button', { name: 'Load external actors' })
    expect(load).toHaveAccessibleDescription(ADMIN_NOTICE)
    await activate(load)
    expect(requests.some(({ path }) => path.startsWith('external/agent-mail/'))).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('leaves the Mail setup panel readable while skipping installation reads for members', async () => {
    const { requests } = await authenticate('member', [1], () => jsonResponse({ director_key_configured: true }))
    renderPage(<HarnessSetup />)
    expect(within(screen.getByRole('region', { name: 'Agent Mail' })).getByText(ADMIN_NOTICE)).toBeVisible()
    await act(async () => {})
    expect(requests.some(({ path }) => path.startsWith('agent-mail/install/'))).toBe(false)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('keeps canonical pane termination enabled for members and shows the backend refusal', async () => {
    const { fetch, requests } = await authenticate('member', [1], () => jsonResponse({ detail: 'admin_required' }, 403))
    const session = { tmux_target: 'fixture:0.0', session_name: 'fixture' } as CCSession
    renderPage(<KillSessionDialog open session={session} isWorktreeSession={false}
      onOpenChange={vi.fn()} onKilled={vi.fn()} />)
    const button = screen.getByRole('button', { name: 'Kill' })
    expect(button).not.toHaveAttribute('aria-disabled')
    fireEvent.click(button)
    await waitFor(() => expect(requests.some(({ path, method }) => path === 'agent-bridge/sessions/fixture' && method === 'DELETE')).toBe(true))
    expect(await screen.findByText(/admin/i, { selector: 'p.text-destructive' })).toBeVisible()
    const headers = new Headers(fetch.mock.calls.find(([, init]) => init?.method === 'DELETE')?.[1]?.headers)
    expect(headers.get('X-Synth-City-User-Session')).toBe(SESSION)
    expect(headers.has('X-Synth-City-Operator-Token')).toBe(false)
  })

  it('shows a bound session while preventing member wake audit and writes', async () => {
    const { requests } = await authenticate('member', [1], () => jsonResponse({ attempts: [] }))
    const session = {
      cwd: '/fixture', session_name: 'fixture', tmux_target: 'fixture:0.0', team_preset_id: 1,
      mail_member_id: 10, mail_mcp_session_id: 11, mail_wake_enabled: false,
    } as CCSession
    renderPage(<SessionCard session={session} gridPosition={null} onClick={vi.fn()} onRefresh={vi.fn()} onKill={vi.fn()} />)
    await userEvent.click(screen.getByText('Technical details'))
    await userEvent.click(screen.getByRole('button', { name: 'Wake details' }))
    const toggle = screen.getByRole('checkbox', { name: 'Enable wake participation for 11' })
    expect(toggle).toHaveAccessibleDescription(ADMIN_NOTICE)
    await activate(toggle)
    expect(toggle).not.toBeChecked()
    expect(requests.some(({ path }) => path.startsWith('agent-mail/'))).toBe(false)
  })
})

// #3301: unknown is not denied. The server decides who gets the advisories, so an answer it gave is shown.
describe('installation advisories while the sign-in status is not known', () => {
  const team = {
    id: 12, name: 'Synthetic team', autonomy_enabled: false, leader_slot_id: 101, updated_at: STARTED,
    slots: ['Leader', 'Worker'].map((role, index) => ({
      id: 101 + index, display_name: role, enabled: true, provider: 'codex-cli', role, repo_path: '/synthetic/checkout',
      area_labels: [], expertise: null, charter: null, sort_order: index,
    })),
  }
  const scope = {
    id: 55, preset_id: 12, repo_owner: 'example', repo_name: 'synthetic-product', repo_path: '/synthetic/checkout',
    dispatch_label: 'albiex-synth-city-ready', design_label: 'albiex-synth-city-design', base_ref: 'origin/HEAD',
    github_auth_mode: 'ambient', github_auth_configured: true, github_poll_token_configured: true, enabled: false,
  }

  it.each(['pending', 'failed'] as const)('shows them to a stored session while the status read is %s', async (status) => {
    const served = fixtureFetch(path => {
      if (path === 'auth/status') return status === 'failed' ? jsonResponse({}, 500) : new Promise<Response>(() => {})
      if (path === 'agent-teams/presets') return jsonResponse({ presets: [team] })
      if (path === 'agent-teams/presets/12/github-scopes') return jsonResponse({ scopes: [scope] })
      if (path === 'factory/setup-preflight') return jsonResponse({ status: 'ready', observed_at: STARTED, checks: {} })
      if (path === 'agent-teams/configuration-observation') {
        return jsonResponse({ observed_at: STARTED, complete: true, presets: [team], scopes: [scope] })
      }
      if (path === 'agent-teams/github-scopes/55/activation-readiness') return jsonResponse({
        status: 'ready', observed_at: STARTED, blockers: [], cache_state: 'fresh', warnings: [],
        would_block: [{ code: 'github.ci_on_base', state: 'fail', summary: 'CI should run on the base', checked_at: null }],
      })
      return jsonResponse(scope)
    })
    setUserSession(SESSION)
    void refreshAuth() // the app's session gate starts this read
    renderPage(<RepositorySetupPage />)
    for (const [label, value] of [
      ['Repository owner', 'example'], ['Repository name', 'synthetic-product'], ['Primary checkout path', '/synthetic/checkout'],
    ]) fireEvent.change(screen.getByLabelText(label), { target: { value } })
    fireEvent.click(screen.getByRole('button', { name: 'Check access and labels' }))
    const next = screen.getByRole('button', { name: 'Continue to configuration' })
    await waitFor(() => expect(next).toBeEnabled())
    fireEvent.click(next)
    fireEvent.change(screen.getByLabelText('Team setup'), { target: { value: 'existing' } })
    await screen.findByRole('option', { name: /Synthetic team/ })
    fireEvent.change(screen.getByLabelText('Team'), { target: { value: '12' } })
    for (const name of ['Continue', 'Continue', 'Review setup']) fireEvent.click(screen.getByRole('button', { name }))
    fireEvent.click(screen.getByLabelText(/Save configuration only/))
    fireEvent.click(screen.getByRole('button', { name: 'Save configuration' }))
    await screen.findByText(/Saved configuration/)
    fireEvent.click(screen.getByRole('button', { name: 'Review current activation and overlap' }))

    expect(await screen.findByText('CI should run on the base')).toBeVisible()
    expect(served.requests.filter(request => request.path.endsWith('/activation-readiness'))).toHaveLength(1)
  })
})

describe('SI-A11 register an outside tool', () => {
  const ACTORS = 'external/agent-mail/actors'
  const REQUIRED = { remembered_sessions: true }
  const TOKEN = 'synthetic-one-time-token'
  const REGISTER = 'Register an outside tool'
  const actor = { id: 9, actor_key: 'release-bot', display_name: 'Release bot', kind: 'supervisor',
    created_at: STARTED, last_used_at: null, revoked_at: null }

  /** A signed-in admin where sign-in is required, with the form filled in and sent once. */
  async function register(answer: () => Response | Promise<Response>) {
    const served = await authenticate('admin', [], (path, _query, options) => {
      if (path !== ACTORS) return jsonResponse({}, 404)
      return options?.method === 'POST' ? answer() : jsonResponse([])
    }, REQUIRED)
    const user = userEvent.setup()
    renderPage(<ExternalActorsPage />)
    expect(await screen.findByText('No external actors.')).toBeVisible()
    await user.click(screen.getByRole('button', { name: REGISTER }))
    const form = await screen.findByRole('dialog', { name: REGISTER })
    expect(within(form).getByLabelText('Kind')).toHaveValue('external_tool')
    await user.type(within(form).getByLabelText('Key'), actor.actor_key)
    await user.type(within(form).getByLabelText('Name'), actor.display_name)
    await user.clear(within(form).getByLabelText('Kind'))
    await user.type(within(form).getByLabelText('Kind'), actor.kind)
    await user.click(within(form).getByRole('button', { name: 'Register' }))
    return { ...served, user, form, posts: () => served.fetch.mock.calls.filter(([, init]) => init?.method === 'POST') }
  }

  it.each(['the same admin', 'another session', 'a member now', 'an unknown role'])('sends the request once and shows the token only to %s', async (holder) => {
    let finish!: (response: Response) => void
    const { user, form, posts, changeRole } = await register(() => new Promise<Response>(resolve => { finish = resolve }))
    // Neither a second submit nor Escape does anything while the answer is open.
    fireEvent.submit(form.querySelector('form')!)
    await user.keyboard('{Escape}')
    expect(form).toBeVisible()
    expect(posts()).toHaveLength(1)
    const [url, init] = posts()[0]
    expect(String(url)).toMatch(new RegExp(`/${ACTORS}$`))
    expect(JSON.parse(String(init?.body))).toEqual({
      actor_key: 'release-bot', display_name: 'Release bot', kind: 'supervisor', register_external: true,
    })
    const headers = new Headers(init?.headers)
    expect(headers.get('X-Synth-City-User-Session')).toBe(SESSION)
    expect(headers.has('X-Synth-City-Operator-Token')).toBe(false)

    if (holder === 'another session') setUserSession('synthetic-second-session')
    const role = { 'a member now': 'member', 'an unknown role': 'unknown' }[holder] ?? 'admin'
    if (holder !== 'the same admin') await changeRole(role as 'admin' | 'member', [])
    await act(async () => { finish(jsonResponse({ actor, token: TOKEN })) })
    if (holder === 'the same admin') {
      const reveal = await screen.findByRole('dialog', { name: 'New token' })
      expect(within(reveal).getByText(TOKEN)).toBeVisible()
      await user.click(within(reveal).getByRole('button', { name: 'Done' }))
      expect(screen.getByRole('heading', { name: 'Release bot' })).toBeVisible()
      expect(screen.queryByRole('dialog')).toBeNull()
    }
    expect(document.body.textContent).not.toContain(TOKEN)
    for (const storage of [localStorage, sessionStorage]) expect(JSON.stringify(storage)).not.toContain(TOKEN)
  })

  it.each([
    [403, 'local_request_required', /factory’s own computer, at localhost/],
    [403, 'admin_required', /Only an admin/],
    [409, 'external_actor_key_exists', /already uses this key/],
    [400, 'actor_key must be 2-80 chars using letters, numbers, _, ., :, or -', /key needs 2 to 80/],
    [400, 'display_name is required', /Enter a name/],
    [400, 'kind must be 80 chars or less', /kind can have at most 80/],
    [503, 'external_actor_busy', /busy.*Nothing was registered/],
    [503, 'external_actor_audit_unavailable', /audit record.*Nothing was registered/],
    [500, 'fixture internal text', /Could not confirm.*Refresh the list/],
  ])('explains refusal %i %s and keeps what was typed', async (status, detail, sentence) => {
    const { form } = await register(() => jsonResponse({ detail }, status))
    const alert = await within(form).findByRole('alert')
    expect(alert).toHaveTextContent(sentence)
    expect(alert).not.toHaveTextContent(detail)
    expect(within(form).getByLabelText('Key')).toHaveValue('release-bot')
    expect(within(form).getByRole('button', { name: 'Register' })).toBeEnabled()
    expect(screen.queryByRole('dialog', { name: 'New token' })).toBeNull()
  })

  it.each([
    ['sign-in is not required', 'admin', {}],
    ['only the emergency key is held', 'key', REQUIRED],
    ['a member is signed in', 'member', REQUIRED],
  ] as const)('is not offered when %s', async (_state, holder, status) => {
    const { requests } = await authenticate(holder === 'member' ? 'member' : 'admin', [], path =>
      path === ACTORS ? jsonResponse([actor]) : jsonResponse({}, 404), status)
    if (holder === 'key') {
      clearUserSession()
      setOperatorToken('synthetic-stored-key')
      await act(refreshAuth)
    }
    renderPage(<ExternalActorsPage />)
    if (holder !== 'member') expect(await screen.findByRole('button', { name: 'Rotate Release bot' })).toBeEnabled()
    expect(screen.queryByRole('button', { name: REGISTER })).toBeNull()
    expect(requests.some(({ method }) => method === 'POST')).toBe(false)
    // The request itself refuses the key too: with it, the route would rotate the token of an existing actor.
    await expect(async () => registerExternalActor(
      { actor_key: 'release-bot', display_name: 'Release bot', kind: 'supervisor' }, { kind: 'key', token: 'synthetic-stored-key' },
    )).rejects.toThrow('session')
    expect(requests.some(({ method }) => method === 'POST')).toBe(false)
  })
})

describe('S3-b3 Mail recipients and credentials', () => {
  const actorEndpoint = 'external/agent-mail/actors'
  const mailEndpoint = 'external/agent-mail/messages'
  const nextSession = 'synthetic-second-session'

  it('provisions separately after sign-out and keeps only the tab key across identities', async () => {
    const sent: { path: string; credentials: string[]; key?: string }[] = []
    fixtureFetch((path, _query, init) => {
      const headers = new Headers(init?.headers)
      const credentials = CREDENTIAL_HEADERS.flatMap(name => {
        const value = headers.get(name)
        return value ? [value] : []
      })
      if (path === actorEndpoint) {
        const key = JSON.parse(String(init?.body)).actor_key as string
        sent.push({ path, credentials, key })
        return jsonResponse({ token: credentials[0] === SESSION ? 'actor-first' : 'actor-second' })
      }
      sent.push({ path, credentials })
      return jsonResponse({})
    })
    sessionStorage.setItem(PRODUCT_STORAGE_KEYS.actorToken, 'synthetic-persisted-bearer')
    setOperatorToken('synthetic-stored-key')
    setUserSession(SESSION)
    await actorFetch(mailEndpoint, { method: 'POST' })
    await actorFetch(mailEndpoint, { method: 'POST' })
    await endSession(async () => new Response(null, { status: 204 }))
    setUserSession(nextSession)
    await actorFetch(mailEndpoint, { method: 'POST' })

    expect(sent.map(({ path, credentials }) => [path, credentials])).toEqual([
      [actorEndpoint, [SESSION]],
      [mailEndpoint, ['Bearer actor-first']],
      [mailEndpoint, ['Bearer actor-first']],
      [actorEndpoint, [nextSession]],
      [mailEndpoint, ['Bearer actor-second']],
    ])
    expect(sent[0].key).toBeTruthy()
    expect(sent[3].key).toBe(sent[0].key)
    expect(sessionStorage.getItem(PRODUCT_STORAGE_KEYS.actorToken)).toBeNull()
  })

  it('discards late provisioning after the browser account changes', async () => {
    let finish!: (response: Response) => void
    const pending = new Promise<Response>(resolve => { finish = resolve })
    const { fetch, requests } = fixtureFetch((path, _query, init) => {
      if (path !== actorEndpoint) return jsonResponse({})
      const session = new Headers(init?.headers).get('X-Synth-City-User-Session')
      return session === SESSION ? pending : jsonResponse({ token: 'actor-current' })
    })
    setUserSession(SESSION)
    const old = expect(actorFetch(mailEndpoint, { method: 'POST' })).rejects.toThrow('The signed-in session changed.')
    await waitFor(() => expect(requests.some(r => r.path === actorEndpoint)).toBe(true))
    setUserSession(nextSession)
    await actorFetch(mailEndpoint, { method: 'POST' })
    finish(jsonResponse({ token: 'actor-obsolete' }))
    await old
    await actorFetch(mailEndpoint, { method: 'POST' })

    const deliveries = fetch.mock.calls.filter(([url]) => String(url).endsWith(mailEndpoint))
    expect(deliveries.map(([, init]) => new Headers(init?.headers).get('Authorization'))).toEqual([
      'Bearer actor-current', 'Bearer actor-current',
    ])
    expect(requests.filter(r => r.path === actorEndpoint)).toHaveLength(2)
    expect(sessionStorage.getItem(PRODUCT_STORAGE_KEYS.actorToken)).toBeNull()
  })

  it('tells a member with no team why Write a message is held back, by mouse and keyboard', async () => {
    await authenticate('member', [], (path) => {
      if (path === 'agent-mail/authentication-status') return jsonResponse({ director_key_configured: true })
      if (path === 'agent-mail/team') return jsonResponse({ members: MEMBERS })
      if (path === 'agent-mail/messages') return jsonResponse([])
      return jsonResponse({}, 403)
    })
    renderPage(<><Toaster /><AgentMailPage /></>)
    await screen.findByText('Own agent')
    const button = screen.getByRole('button', { name: 'Write a message' })
    const notices = () => within(screen.getByRole('region', { name: /Notifications/ }))
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button).toHaveAccessibleDescription(MAIL_NOTICE)
    const user = userEvent.setup()

    await user.click(button)
    expect(await notices().findByText(MAIL_NOTICE)).toBeVisible()
    await act(async () => { toast.dismiss() })
    await waitFor(() => expect(notices().queryByText(MAIL_NOTICE)).toBeNull())

    button.focus()
    await user.keyboard('{Enter}')
    expect(await notices().findByText(MAIL_NOTICE)).toBeVisible()
    expect(button).toHaveFocus()
    expect(screen.queryByRole('dialog')).toBeNull()
    await act(async () => { toast.dismiss() })
  })

  it('keeps both teams readable but filters Compose targets and blocks a stale actor send after provisioning', async () => {
    let releaseActor!: () => void
    const provision = new Promise<Response>((resolve) => {
      releaseActor = () => resolve(jsonResponse({ token: 'synthetic-mail-actor' }))
    })
    const { fetch, requests, changeRole } = await authenticate('member', [1], (path) => {
      if (path === 'agent-mail/authentication-status') return jsonResponse({ director_key_configured: true })
      if (path === 'agent-mail/team') return jsonResponse({ members: MEMBERS })
      if (path === 'agent-mail/messages') return jsonResponse([])
      if (path === 'external/agent-mail/actors') return provision
      return jsonResponse({}, 403)
    })
    setOperatorToken('synthetic-stored-key')
    renderPage(<AgentMailPage />)
    await screen.findByText('Own agent')
    expect(screen.getByText('Foreign agent')).toBeVisible()
    expect(requests.some(({ path }) => path === 'agent-mail/install/status')).toBe(false)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Write a message' }))
    const dialog = await screen.findByRole('dialog', { name: 'Compose Agent Mail' })
    const [kind] = within(dialog).getAllByRole('combobox')
    const target = () => within(dialog).getAllByRole('combobox')[1]
    await user.click(kind)
    await user.click(screen.getByRole('option', { name: 'Broadcast' }))
    await user.click(target())
    expect(screen.getByRole('option', { name: 'One (team preset)' })).toBeVisible()
    expect(screen.queryByRole('option', { name: /Two|repository/ })).toBeNull()
    await user.keyboard('{Escape}')
    await user.click(kind)
    await user.click(screen.getByRole('option', { name: 'Message' }))
    await user.click(target())
    expect(screen.queryByRole('option', { name: /Foreign agent/ })).toBeNull()
    await user.click(screen.getByRole('option', { name: /Own agent/ }))
    await user.type(within(dialog).getByLabelText('Body'), 'Synthetic note')
    const button = within(dialog).getByRole('button', { name: 'Send' })
    await user.click(button)
    await waitFor(() => expect(requests.some(({ path }) => path === 'external/agent-mail/actors')).toBe(true))
    const headers = new Headers(fetch.mock.calls.find(([url]) => String(url).endsWith('/external/agent-mail/actors'))?.[1]?.headers)
    expect(headers.get('X-Synth-City-User-Session')).toBe(SESSION)
    expect(headers.has('X-Synth-City-Operator-Token')).toBe(false)
    await changeRole('member', [2])
    await act(async () => { releaseActor() })
    expect(button).toHaveAccessibleDescription(MAIL_NOTICE)
    expect(requests.some(({ path }) => path === 'external/agent-mail/messages')).toBe(false)
    fireEvent.submit(button.closest('form')!)
    expect(requests.some(({ path }) => path === 'external/agent-mail/messages')).toBe(false)
  })

  it('keeps a foreign thread readable and makes reply a no-op until it is in scope', async () => {
    const root = thread(20)
    const { fetch, requests, changeRole } = await authenticate('member', [1], (path) => {
      if (path === 'agent-mail/messages/20/thread') return jsonResponse({ root, replies: [] })
      if (path === 'external/agent-mail/actors') return jsonResponse({ token: 'synthetic-actor' })
      if (path.endsWith('/threads/20/replies')) return jsonResponse({ message: root })
      return jsonResponse({}, 404)
    })
    renderPage(<ThreadDialog message={root} members={MEMBERS} open onOpenChange={vi.fn()} onChanged={vi.fn()} />)
    expect(await screen.findByText('Fixture Mail body')).toBeVisible()
    const button = screen.getByRole('button', { name: 'Send reply' })
    expect(button).toHaveAccessibleDescription(MAIL_NOTICE)
    await userEvent.type(screen.getByRole('textbox', { name: 'Reply' }), 'Synthetic reply')
    await activate(button)
    fireEvent.submit(button.closest('form')!)
    expect(requests.some(({ method }) => method === 'POST')).toBe(false)
    await changeRole('member', [2])
    fireEvent.click(button)
    await waitFor(() => expect(requests.some(({ path }) => path.endsWith('/threads/20/replies'))).toBe(true))
    const headers = new Headers(fetch.mock.calls.find(([url]) => String(url).endsWith('/threads/20/replies'))?.[1]?.headers)
    expect(headers.get('Authorization')).toBe('Bearer synthetic-actor')
    expect(headers.has('X-Synth-City-User-Session')).toBe(false)
    expect(headers.has('X-Synth-City-Operator-Token')).toBe(false)
  })
})
