import { MemoryRouter } from 'react-router-dom'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { Bottlenecks } from '../src/features/factory/components/campaign/Bottlenecks'
import { reasonsText, reasonText } from '../src/features/factory/components/campaign/campaignReasons'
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
    render(<MemoryRouter><CampaignHealth teamId={9} campaignId={41} state={state} /></MemoryRouter>)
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
})
