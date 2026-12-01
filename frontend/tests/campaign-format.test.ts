import { describe, expect, it } from 'vitest'
import type { HealthBottleneckStage } from '@/types/factory'
import { bottleneckStageLabel, formatPercent, formatUsd, isTinyPercent, joinWithAnd } from '@/features/factory/components/campaign/campaignFormat'

// #1663 part B: the one implementation of each campaign formatter.
const stage = (over: Partial<HealthBottleneckStage>): HealthBottleneckStage => ({
  key: 'k', group: 'waiting', stage: 'decision', actor: 'the Leader', credited_seconds: 60, share: 0.5, items: 1,
  median_seconds: 60, small_sample: false, coverage: 'full', ...over,
})

describe('the shared campaign formatters', () => {
  it('shows cents below 100 dollars and none from 100 dollars', () => {
    expect(formatUsd(99.5)).toBe('$99.50')
    expect(formatUsd(100.4)).toBe('$100')
    expect(formatUsd(0)).toBe('$0.00')
  })

  it('joins zero, one, two and three names', () => {
    expect([[], ['a'], ['a', 'b'], ['a', 'b', 'c']].map(joinWithAnd)).toEqual(['', 'a', 'a and b', 'a, b and c'])
  })

  it('names the actor and the stage of a wait, and the actor of a process stage', () => {
    expect(bottleneckStageLabel(stage({ stage: 'effort_wait' }))).toBe('Waiting for the Leader (effort wait)')
    expect(bottleneckStageLabel(stage({ group: 'process', stage: 'required_check', actor: 'e2e' }))).toBe('Required check: e2e')
  })

  it('never rounds a share above zero down to 0%', () => {
    expect([0, 0.04, 0.1, 12.34].map(formatPercent)).toEqual(['0%', '<0.1%', '0.1%', '12.3%'])
    // One threshold decision for both callers; the sample view passes its fraction times 100.
    expect([0, 0.0004, 0.0009999, 0.001].map((fraction) => isTinyPercent(fraction * 100))).toEqual([false, true, true, false])
  })
})
