/**
 * Portfolio generation & rebalancing API service
 */
import api from '../api'

export interface PortfolioRequest {
  capital: number
  industry_cap?: number
  group_by?: 'tdx_l1' | 'anchor_industry'
  rank_by?: 'score' | 'win_prob' | 'pb_rel'
  exclude_loss?: boolean
  exclude_high_risk?: boolean
  min_score?: number
  top_n_per_industry?: number
  scale_to_cap?: boolean
  account_id?: string | null
}

export interface PortfolioCandidate {
  ts_code: string
  name: string
  industry: string
  tdx_l1: string
  tdx_l2: string
  anchor_industry: string
  pb: number
  pe_ttm: number | null
  pe_is_loss: boolean
  anchor_pb: number
  anchor_pe: number
  pb_rel: number
  win_prob: number
  win_prob_pb: number
  win_prob_pe: number | null
  alloc_ratio: number
  score: number
  pb_score: number | null
  pe_score: number | null
  dist_score: number | null
  risk_level: string
  close_price: number | null
  rise_from_1y_low_pct: number | null
  in_stock_pool: boolean
  suggested_amt: number
  suggested_shares: number
  actual_amt: number
}

export interface PortfolioRow extends PortfolioCandidate {
  alternatives: PortfolioCandidate[]
  current_mv: number
  current_ratio: number
  current_holdings: Array<{
    ts_code: string
    name: string
    quantity: number
    market_value: number
  }>
  gap_amt: number
  rebalance_status: 'new' | 'underweight' | 'balanced' | 'overweight'
}

export interface PortfolioSummary {
  total_capital: number
  total_invested: number
  total_actual_invested: number
  invest_ratio: number
  raw_invest_ratio: number
  cash_reserved: number
  industries_count: number
  min_industries_target: number
  is_compliant: boolean
  max_total_ratio: number
  target_ratio_by_market_pb: number | null
  effective_cap_ratio: number
  was_scaled: boolean
  scale_factor: number
  avg_win_prob: number
  avg_score: number
  data_date: string
  data_source: string
  market_pb?: number | null
  market_pb_date?: string | null
  filtered_stats: {
    st_or_delist: number
    loss: number
    high_risk: number
    min_score: number
  }
  account_comparison: {
    enabled: boolean
    account_id: string | null
    account_name: string
    total_assets: number
    cash_balance: number
    current_market_value: number
    current_position_ratio: number
    underweight_count: number
    overweight_count: number
    balanced_count: number
    extra_held_industries: Array<{
      industry: string
      current_mv: number
      current_ratio: number
      stocks: Array<{ ts_code: string; name: string; quantity: number; market_value: number }>
    }>
  }
}

export const portfolioService = {
  getDefaults(accountId?: string | null) {
    const qs = accountId ? `?account_id=${encodeURIComponent(accountId)}` : ''
    return api.get(`/api/portfolio/defaults${qs}`)
  },

  generate(params: PortfolioRequest) {
    return api.post('/api/portfolio/generate', params)
  },
}
