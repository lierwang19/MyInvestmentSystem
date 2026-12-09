import { describe, expect, it } from 'vitest'
import { riseFromLow, orderSnapshotHoldings } from './holdingMetrics'

describe('holding rise from low', () => {
  it('replaces price, PB and score together without losing the user row order', () => {
    const previous = [{ ts_code: 'B', price: 10, pb: .4, score: 90 }, { ts_code: 'A', price: 1, pb: .1, score: 95 }]
    const next = [{ ts_code: 'A', price: 2, pb: .2, score: 80 }, { ts_code: 'B', price: 11, pb: .9, score: 50 }]
    const updated = orderSnapshotHoldings(previous, next)
    expect(updated).toEqual([next[1], next[0]])
    expect(previous[0]!.pb).toBe(.4)
  })
  it('does not turn unusable history into a zero return', () => {
    for (const low of [null, undefined, 0, NaN, Infinity]) {
      expect(riseFromLow(9.87, low)).toBeNull()
    }
    expect(riseFromLow(0, 10)).toBeNull()
  })
  it('measures the upward distance from negative adjusted lows', () => {
    expect(riseFromLow(6.94, -1.14)).toBe(708.77)
    expect(riseFromLow(12, -4.71)).toBe(354.78)
    expect(riseFromLow(13, -4.71)).toBe(376.01)
  })
  it('preserves a true zero return', () => {
    expect(riseFromLow(10, 10)).toBe(0)
  })
  it('updates the return as live price changes against the same historical low', () => {
    expect(riseFromLow(12, 10)).toBe(20)
    expect(riseFromLow(13, 10)).toBe(30)
  })
})
