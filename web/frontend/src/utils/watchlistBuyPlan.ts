export interface HoldingBrief {
  ts_code: string
  name: string
  quantity: number
  market_value: number
  actual_weight: number
  cost?: number
  total_cost?: number
  profit?: number
  profit_pct?: number
  industry_l1?: string
  industry?: string
}

export interface BuyPlanInput {
  price: number | null
  totalAssets: number
  cashBalance: number
  holdingMarketValue: number
  industryMarketValue: number
  /** 百分比数值，例如 3.0 表示 3.0%（来自策略配置 position_limits.max_industry_pct） */
  maxIndustryPct: number
  /** 百分比数值，若策略配置未单独指定则与 maxIndustryPct 一致 */
  maxStockPct?: number
}

export interface BuyPlanResult {
  stockLimitPct: number
  industryLimitPct: number
  currentStockPct: number
  currentIndustryPct: number
  stockRoomAmount: number
  industryRoomAmount: number
  cashAmount: number
  maxBudget: number
  suggestedShares: number
  suggestedAmount: number
  limitingFactor: 'stock' | 'industry' | 'cash' | 'no_price' | 'no_assets'
  limitingReason: string
}

export function computeWatchlistBuyPlan(input: BuyPlanInput): BuyPlanResult {
  const industryLimitPct = Math.max(0, Number(input.maxIndustryPct) || 0)
  const stockLimitPct = Math.max(
    0,
    input.maxStockPct != null ? Number(input.maxStockPct) : industryLimitPct
  )
  const totalAssets = Math.max(0, Number(input.totalAssets) || 0)
  const cashAmount = Math.max(0, Number(input.cashBalance) || 0)
  const holdingMv = Math.max(0, Number(input.holdingMarketValue) || 0)
  const industryMv = Math.max(0, Number(input.industryMarketValue) || 0)

  const currentStockPct = totalAssets > 0 ? (holdingMv / totalAssets) * 100 : 0
  const currentIndustryPct = totalAssets > 0 ? (industryMv / totalAssets) * 100 : 0

  if (totalAssets <= 0) {
    return {
      stockLimitPct,
      industryLimitPct,
      currentStockPct: 0,
      currentIndustryPct: 0,
      stockRoomAmount: 0,
      industryRoomAmount: 0,
      cashAmount,
      maxBudget: 0,
      suggestedShares: 0,
      suggestedAmount: 0,
      limitingFactor: 'no_assets',
      limitingReason: '账户暂无有效总资产',
    }
  }

  const stockRoomAmount = Math.max(0, totalAssets * (stockLimitPct / 100) - holdingMv)
  const industryRoomAmount = Math.max(0, totalAssets * (industryLimitPct / 100) - industryMv)

  let limitingFactor: BuyPlanResult['limitingFactor'] = 'industry'
  let maxBudget = industryRoomAmount
  if (stockRoomAmount < maxBudget) {
    maxBudget = stockRoomAmount
    limitingFactor = 'stock'
  }
  if (cashAmount < maxBudget) {
    maxBudget = cashAmount
    limitingFactor = 'cash'
  }

  const price = input.price != null && Number.isFinite(input.price) && input.price > 0 ? input.price : null
  if (price == null) {
    return {
      stockLimitPct,
      industryLimitPct,
      currentStockPct,
      currentIndustryPct,
      stockRoomAmount,
      industryRoomAmount,
      cashAmount,
      maxBudget,
      suggestedShares: 0,
      suggestedAmount: 0,
      limitingFactor: 'no_price',
      limitingReason: '缺少有效现价',
    }
  }

  const suggestedShares = Math.floor(maxBudget / price / 100) * 100
  const suggestedAmount = suggestedShares * price

  let limitingReason = ''
  if (suggestedShares <= 0) {
    if (industryRoomAmount <= 0) {
      limitingReason = `该行业已达上限 (${industryLimitPct.toFixed(1)}%)`
    } else if (stockRoomAmount <= 0) {
      limitingReason = `该股已达单股上限 (${stockLimitPct.toFixed(1)}%)`
    } else if (cashAmount < price * 100) {
      limitingReason = '可用现金不足 100 股'
    } else {
      limitingReason = limitingFactor === 'industry' ? '行业余量不足 100 股' : '单股余量不足 100 股'
    }
  } else {
    limitingReason =
      limitingFactor === 'cash'
        ? '受限于可用现金'
        : limitingFactor === 'stock'
          ? `受限于单股上限 (${stockLimitPct.toFixed(1)}%)`
          : `受限于行业上限 (${industryLimitPct.toFixed(1)}%)`
  }

  return {
    stockLimitPct,
    industryLimitPct,
    currentStockPct,
    currentIndustryPct,
    stockRoomAmount,
    industryRoomAmount,
    cashAmount,
    maxBudget,
    suggestedShares,
    suggestedAmount,
    limitingFactor,
    limitingReason,
  }
}
