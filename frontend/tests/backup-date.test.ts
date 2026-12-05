import { describe, expect, it } from 'vitest'
import { formatDate } from '../src/types/backup'
import { formatServerTime } from '../src/lib/serverTime'

describe('backup dates', () => { // invariant
  it('show a backup time like the other pages do, reading a timestamp without a time zone as UTC', () => {
    const created = '2026-12-05T08:30:00'
    expect(formatDate(created)).toBe(formatServerTime(created))
    expect(formatDate(created)).toBe(formatDate(`${created}Z`))
  })
})
