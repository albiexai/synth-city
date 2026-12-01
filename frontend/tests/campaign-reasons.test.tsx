import { MemoryRouter } from 'react-router-dom'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { Bottlenecks } from '../src/features/factory/components/campaign/Bottlenecks'
import { CampaignCI } from '../src/features/factory/components/campaign/CampaignCI'
import { CampaignFlow } from '../src/features/factory/components/campaign/CampaignFlow'
import { CampaignFriction } from '../src/features/factory/components/campaign/CampaignFriction'
import { Coverage, CostDetails } from '../src/features/factory/components/campaign/CampaignMeasures'
import { CampaignSize } from '../src/features/factory/components/campaign/CampaignSize'
import { reasonsText, reasonText, Unknown } from '../src/features/factory/components/campaign/campaignReasons'
import { CampaignHealth } from '../src/features/factory/components/overview/CampaignHealth'
import type { ReadState } from '../src/features/factory/reads'
import type { CampaignHealthResponse, CampaignSnapshot } from '../src/types/factory'

afterEach(cleanup)

// #1663: one reason dictionary for the campaign views, with each repeated reason shown once.
describe('campaign reason codes', () => {
  it('reads a known code in words, an unknown code as its own words, and nothing as not recorded', () => {
    expect(reasonText('no_timed_items')).toBe('no item has a recorded time')
    expect(reasonText('some_new_code')).toBe('some new code')
    expect(reasonsText(['actor_unavailable', 'actor_unavailable', 'before_recording']))
      .toBe('the actor is not known, ran before recording began')
    expect(reasonsText([])).toBe('not recorded')
  })

  it('shows the campaign health item time as unknown with a readable reason, and a repeated cost reason once', () => {
    const data = {
      schema_version: 1, campaign_id: 41, source: 'live', as_of: '2026-11-28T12:00:00Z',
      item_time: { items: 3, timed: 0, coverage: 'unavailable', unknown_reasons: [], bands: [] }, item_time_reason: null,
      cost: { value_usd: null, coverage: 'unavailable', members_total: null, members_known: null, unknown_members: [],
        prices_as_of: null, reasons: ['cost_not_recorded', 'cost_not_recorded'] },
      bottleneck: null, bottleneck_reason: null,
    } as unknown as CampaignHealthResponse
    const state: ReadState<CampaignHealthResponse> = { data, error: null, refreshing: false, retrying: false, stopped: false }
    render(<MemoryRouter><CampaignHealth campaignId={41} state={state} /></MemoryRouter>)
    const block = screen.getByRole('group', { name: 'Campaign health' })
    expect(block).toHaveTextContent('unknown · no item has a recorded time')
    expect(block).toHaveTextContent('unknown · the cost is not recorded yet')
    expect(block.textContent).not.toMatch(/not recorded yet, the cost/)
  })

  it('shows a repeated reason of the bottleneck ranking once', () => {
    const window = { window: 'whole_campaign', label: 'Whole campaign', started_at: '2026-11-26T08:00:00', as_of: '2026-11-28T14:20:00',
      coverage: 'partial', unknown_reasons: ['actor_unavailable', 'actor_unavailable'], items: 0, credited_seconds: 0,
      state: 'unknown', stages: [], largest_observed: null }
    const snapshot = { bottlenecks: { whole_campaign: window, last_four_hours: window, minimum_share: 0.1, minimum_items: 5,
      new_since_last_visit: null } } as unknown as CampaignSnapshot
    render(<MemoryRouter><Bottlenecks snapshot={snapshot} campaignId={41} teamId={null} pinned /></MemoryRouter>)
    const text = screen.getByRole('heading', { name: 'Top bottlenecks' }).closest('section')!.textContent!
    expect(text).toContain('partial · the actor is not known')
    expect(text).not.toMatch(/the actor is not known, the actor is not known/)
  })

  // #1803: unknown and partial data carry their word, a border style and a visible reason. Colour carries nothing.
  it('shows unknown as a dashed chip with its reason as visible text, and no hover text', () => {
    const { container } = render(<Unknown reasons={['no_native_session']} />)
    const chip = screen.getByText('unknown')
    expect(chip).toHaveClass('border-dashed')
    expect(container).toHaveTextContent('unknown · no usage log was found for this session')
    expect(container.querySelector('[title]')).toBeNull()
  })

  it('draws partial coverage solid, unavailable coverage dashed, and full coverage as plain text', () => {
    render(<><Coverage coverage="partial" /><Coverage coverage="unavailable" /><Coverage coverage="full" /></>)
    expect(screen.getByText('partial')).toHaveClass('border', 'border-solid')
    expect(screen.getByText('unavailable')).toHaveClass('border', 'border-dashed')
    expect(screen.getByText('full', { exact: false }).closest('span')).toBeNull()
  })

  it('words every code that the snapshot, cost and list services write, with no underscore and no raw code', () => {
    const codes = ['ambiguous_tracking', 'item_lifetime_changed_during_read', 'no_attempt_recorded', 'no_forward_coverage_marker',
      'dispatch_before_instrumentation', 'conclusion_or_order_not_recorded', 'merge_time_not_recorded', 'membership_unavailable',
      'rate_limit_history_incomplete', 'slot_history_not_recorded', 'no_observations', 'change_comparison_not_recorded',
      'binding_unverified', 'competing_binding', 'no_native_session', 'session_files_ambiguous', 'session_mismatch', 'no_members',
      'team_retired']
    for (const code of codes) {
      const words = reasonText(code)
      expect(words, code).not.toContain('_')
      expect(words, code).not.toBe(code.replaceAll('_', ' '))
      expect(words, code).not.toMatch(/\b(two|three|both)\b/) // a count in the wording is wrong when more than that many are involved
    }
    // The diagnoses state only what the cost readers establish (V1 review 6126494925).
    expect(reasonText('binding_unverified')).toBe("the member's session could not be verified")
    expect(reasonText('no_native_session')).toBe('no usage log was found for this session')
    expect(reasonText('competing_binding')).toBe('more than one member claims the same session')
    expect(reasonText('session_files_ambiguous')).toBe('more than one file matches the session')
    // session_mismatch can come before any log is read, so it points at no evidence. team_retired covers a deleted team too.
    expect(reasonText('session_mismatch')).toBe('the session could not be matched to this member')
    expect(reasonText('team_retired')).toBe('the original team is no longer available')
  })

  it('gives Size, Flow and the bottleneck stages the same chips and the shared wording, and keeps the full text', () => {
    const measure = { items: 2, median: 12.5, largest: 20, unknown: 1, coverage: 'partial', unknown_reasons: ['no_attempt_recorded'] }
    const size = { prs_merged: 2, prs_coverage: 'full', unknown_prs: 0, lines: measure, files: { ...measure, coverage: 'unavailable' },
      team_size: 6, model_changes: null, member_changes: null, changes_reason: 'slot_history_not_recorded',
      mail_messages: 3, mail_by_role: [], coverage: 'full', unknown_reasons: [] }
    // A snapshot from before a section has the same dashed chip, and its explanation stays visible, in all five sections.
    const old = { flow: null, bottlenecks: null, started_at: '2026-11-26T08:00:00', as_of: '2026-11-28T14:20:00' } as unknown as CampaignSnapshot
    const sections = [<CampaignSize size={null} />, <MemoryRouter><CampaignFlow snapshot={old} /></MemoryRouter>,
      <MemoryRouter><Bottlenecks snapshot={old} campaignId={41} teamId={null} pinned /></MemoryRouter>,
      <CampaignFriction friction={null} />, <CampaignCI ci={null} />]
    for (const section of sections) {
      const { container: fallback } = render(section)
      expect(screen.getByText('unknown')).toHaveClass('border-dashed')
      expect(fallback).toHaveTextContent(/unknown · the snapshot has no (size|flow|friction|CI) measures|unknown · the snapshot has no ranking/)
      cleanup()
    }
    const { container } = render(<CampaignSize size={size as never} />)
    expect(container).toHaveTextContent('full coverage')
    expect(screen.getByText('partial')).toHaveClass('border-solid')
    expect(screen.getByText('unavailable')).toHaveClass('border-dashed')
    expect(container).toHaveTextContent('no attempt is recorded for the item')
    expect(container).toHaveTextContent('slot changes are not recorded yet')
    cleanup()
    const flow = { merges: 2, unknown_merges: 0, coverage: 'partial', marker_coverage: 'full', unknown_reasons: ['merge_time_not_recorded'],
      weeks: [], days: [], markers: [], paused: [] }
    const snapshot = { flow, started_at: '2026-11-26T08:00:00', as_of: '2026-11-28T14:20:00' } as unknown as CampaignSnapshot
    render(<MemoryRouter><CampaignFlow snapshot={snapshot} /></MemoryRouter>)
    expect(screen.getByText('partial')).toHaveClass('border-solid')
    expect(screen.getByRole('region', { name: 'Flow' })).toHaveTextContent('the merge time is not recorded')
    cleanup()
    const stage = { key: 'a', coverage: 'full', unknown_reasons: [] }
    const window = { window: 'whole_campaign', label: 'Whole campaign', started_at: '2026-11-26T08:00:00', as_of: '2026-11-28T14:20:00',
      coverage: 'unavailable', unknown_reasons: [], items: 0, credited_seconds: 0, state: 'unknown', stages: [stage], largest_observed: null }
    const bottlenecks = { bottlenecks: { whole_campaign: window, last_four_hours: window, minimum_share: 0.1, minimum_items: 5,
      new_since_last_visit: null } } as unknown as CampaignSnapshot
    render(<MemoryRouter><Bottlenecks snapshot={bottlenecks} campaignId={41} teamId={null} pinned /></MemoryRouter>)
    expect(screen.getByText('unavailable')).toHaveClass('border-dashed')
  })

  it('names the member that a partial cost misses, in plain words, next to a partial chip', () => {
    const cost = { value_usd: 12.5, coverage: 'partial' as const, members_total: 2, members_known: 1,
      unknown_members: [{ member: 'B4', reason: 'binding_unverified' }], prices_as_of: '2026-11-15', reasons: [] }
    const { container } = render(<CostDetails cost={cost as never} headline="text-2xl" surface="tile" unknown={null} />)
    expect(screen.getByText('partial')).toHaveClass('border-solid')
    expect(container).toHaveTextContent('covers 1 of 2 members')
    expect(container).toHaveTextContent("B4 unknown: the member's session could not be verified")
  })
})
