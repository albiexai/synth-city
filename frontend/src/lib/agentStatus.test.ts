import { describe, expect, it } from 'vitest'
import { activityReasonText } from './agentStatus'

describe('activityReasonText', () => { // invariant
  it('explains known reasons in the visible status and keeps the generic text for an unknown one', () => {
    expect(activityReasonText('native_log_unreadable')).toBe(
      "The controller cannot read this member's native activity log. See the install notes for separate controller and agent users.",
    )
    expect(activityReasonText('native_wait_unconfirmed')).toBe(
      'The member is waiting on something other than a question. Its activity cannot be confirmed.',
    )
    expect(activityReasonText('no_such_reason')).toBe('Activity could not be confirmed.')
  })
})
