import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { ApiHttpError } from '@/lib/api'
import type { DeliveryPolicy, TeamGithubScope } from '@/types/agentTeams'
import { DeliveryPolicyDialog } from './DeliveryPolicyDialog'
import { useDeliveryRevisions } from './useDeliveryPolicy'

const api = vi.hoisted(() => ({
  update: vi.fn(),
  history: vi.fn(),
}))
vi.mock('./api', () => ({
  updateTeamGithubDeliveryPolicy: api.update,
  fetchDeliveryPolicyHistory: api.history,
}))
vi.mock('@/features/auth/usePermissions', () => ({
  usePermissions: () => ({ mode: 'session', role: 'admin', canAct: () => true, whyNot: () => null }),
  useDirectorCredential: () => null,
}))
const withOperatorToken = vi.hoisted(() => (run: (token: string) => Promise<unknown>) => run('token'))
vi.mock('./useOperatorTokenFlow', () => ({
  useOperatorTokenFlow: () => ({ withOperatorToken, tokenDialog: null }),
}))

const policy: DeliveryPolicy = {
  required_checks: [],
  owner_contact: 'reports',
  owner_idle_seconds: null,
  owner_nudge_grace_seconds: null,
  owner_observation_wait_seconds: null,
  owner_observation_resume_seconds: 60,
  accepted_base_update: 'disabled',
  broad_checks: 'local',
  checkpoint_delay_report_seconds: null,
  caller_inventory_required: false,
  regression_proof_required: false,
}
const scope = { id: 3, preset_id: 7, delivery_policy: policy, delivery_policy_revision: 4 } as unknown as TeamGithubScope

function Harness() {
  const revisions = useDeliveryRevisions()
  return <DeliveryPolicyDialog scope={scope} revisions={revisions} open onOpenChange={() => undefined} refresh={async () => undefined} onReturnFocus={() => undefined} />
}

afterEach(() => {
  vi.clearAllMocks()
})

it('shows conflict copy that does not tell a policy editor to discard a list', async () => {
  api.history.mockResolvedValue({ events: [] })
  api.update.mockRejectedValue(new ApiHttpError('stale revision', 409))
  render(<Harness />)

  fireEvent.change(await screen.findByLabelText('Accepted base update'), { target: { value: 'merge' } })
  fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'tighten base updates' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))

  const message = await screen.findByText(/nothing was saved/)
  expect(message.textContent).not.toMatch(/Discard your changes to see the current list/)
})
