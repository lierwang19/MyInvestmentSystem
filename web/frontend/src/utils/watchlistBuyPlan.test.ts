import { describe, it, expect } from 'vitest'
import { computeWatchlistBuyPlan } from './watchlistBuyPlan'

describe('computeWatchlistBuyPlan', () => {
  it('limits by industry room and rounds down to 100-share lots', () => {
    // 总资产 100万，行业上限 3% = 3万；同行业已有 1.8万 -> 行业余量 1.2万；现价 11.5 -> 1000 股
    const plan = computeWatchlistBuyPlan({
      price: 11.5,
      totalAssets: 1_000_000,
      cashBalance: 200_000,
      holdingMarketValue: 0,
      industryMarketValue: 18_000,
      maxIndustryPct: 3.0,
    })
    expect(plan.industryRoomAmount).toBeCloseTo(12_000, 2)
    expect(plan.suggestedShares).toBe(1000)
    expect(plan.suggestedAmount).toBeCloseTo(11_500, 2)
    expect(plan.limitingFactor).toBe('industry')
    expect(plan.limitingReason).toContain('行业上限')
  })

  it('limits by available cash when cash is smaller than position room', () => {
    const plan = computeWatchlistBuyPlan({
      price: 20,
      totalAssets: 1_000_000,
      cashBalance: 7_500,
      holdingMarketValue: 0,
      industryMarketValue: 0,
      maxIndustryPct: 3.0,
    })
    expect(plan.suggestedShares).toBe(300)
    expect(plan.limitingFactor).toBe('cash')
    expect(plan.limitingReason).toBe('受限于可用现金')
  })

  it('returns 0 shares when industry is already over limit', () => {
    const plan = computeWatchlistBuyPlan({
      price: 10,
      totalAssets: 1_000_000,
      cashBalance: 100_000,
      holdingMarketValue: 0,
      industryMarketValue: 35_000,
      maxIndustryPct: 3.0,
    })
    expect(plan.suggestedShares).toBe(0)
    expect(plan.limitingReason).toContain('该行业已达上限')
  })

  it('limits by stock room when maxStockPct is tighter than maxIndustryPct', () => {
    const plan = computeWatchlistBuyPlan({
      price: 10,
      totalAssets: 1_000_000,
      cashBalance: 100_000,
      holdingMarketValue: 15_000,
      industryMarketValue: 15_000,
      maxIndustryPct: 5.0,
      maxStockPct: 2.0,
    })
    expect(plan.stockRoomAmount).toBeCloseTo(5_000, 2)
    expect(plan.suggestedShares).toBe(500)
    expect(plan.limitingFactor).toBe('stock')
  })
})
