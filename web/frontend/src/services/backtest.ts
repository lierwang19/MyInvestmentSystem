import api from '../api'

export interface BacktestRunRequest {
  strategy_id: string
  name?: string
  start_date: string
  end_date: string
  init_cash: number
  params_override?: Record<string, any> | null
  rebalance_freq?: 'monthly' | 'quarterly'
  data_mode?: 'auto' | 'pit_full' | 'legacy_daily_valuation'
  async_mode?: boolean
}

export interface BacktestDataRange {
  pit_available: boolean
  legacy_available: boolean
  recommended_mode: 'pit_full' | 'legacy_daily_valuation'
  pit_start: string | null
  pit_end: string | null
  pit_stock_count: number
  legacy_start: string | null
  legacy_end: string | null
  legacy_stock_count: number
  recommended_start: string
  recommended_end: string
}

export interface BacktestSummaryMetrics {
  final_nav: number
  return_pct: number
  cagr_pct?: number
  max_drawdown_pct: number
  benchmark_name?: string
  benchmark_return_pct?: number | null
  alpha_pct?: number | null
  sharpe_ratio?: number | null
  calmar_ratio?: number | null
  avg_position_pct?: number
  max_holdings?: number
  avg_holdings?: number
  buy_count?: number
  sell_count?: number
  trade_count: number
  nav_count: number
  stocks_traded?: number
  win_rate_pct?: number | null
  profit_loss_ratio?: number | null
  total_commission?: number
  total_stamp_tax?: number
  total_fees?: number
  data_mode_used?: string
  universe_stock_count?: number
  rebalance_freq?: string
  error?: string
}

export interface BacktestRecord {
  id: number
  strategy_id: string
  name: string
  start_date: string
  end_date: string
  init_cash: number
  status: string
  progress?: number
  progress_msg?: string | null
  result_json: string | null
  result?: BacktestSummaryMetrics
  params_json?: string | null
  params?: {
    strategy_id?: string
    rebalance_freq?: string
    data_mode_used?: string
    config?: Record<string, any>
  }
  created_at: string
}

export interface NavRecord {
  date: string
  total_nav: number
  cash: number
  market_value: number
  position_pct: number
  holding_count: number
  benchmark_nav?: number | null
  market_pb?: number | null
  drawdown_pct?: number | null
}

export interface TradeRecord {
  id: number
  backtest_id: number
  date: string
  ts_code: string
  name: string
  industry?: string
  action: string
  quantity: number
  price: number
  amount: number
  commission: number
  stamp_tax: number
  reason_text: string
}

export interface PositionSnapshotRecord {
  id?: number
  date: string
  ts_code: string
  name: string
  industry: string
  quantity: number
  avg_cost: number
  market_value: number
  batch_count: number
  weight_pct: number
  unrealized_pnl: number
  unrealized_pnl_pct: number
}

export interface AttributionStockItem {
  ts_code: string
  name: string
  industry: string
  buy_amount: number
  sell_amount: number
  ending_mv: number
  fees: number
  buy_count: number
  sell_count: number
  net_pnl: number
  roi_pct: number
  is_holding: boolean
}

export interface AttributionIndustryItem {
  industry: string
  stock_count: number
  buy_amount: number
  sell_amount: number
  ending_mv: number
  fees: number
  net_pnl: number
  roi_pct: number
}

export const backtestService = {
  getDataRange() {
    return api.get('/api/backtest/data-range')
  },

  runBacktest(body: BacktestRunRequest) {
    return api.post('/api/backtest/run', body, { timeout: body.async_mode ? 30000 : 300000 })
  },

  getStatus(id: number) {
    return api.get(`/api/backtest/${id}/status`)
  },

  cancelBacktest(id: number) {
    return api.post(`/api/backtest/${id}/cancel`)
  },

  listBacktests() {
    return api.get('/api/backtest/list')
  },

  getBacktest(id: number) {
    return api.get(`/api/backtest/${id}`)
  },

  getNav(id: number) {
    return api.get(`/api/backtest/${id}/nav`)
  },

  getTrades(id: number) {
    return api.get(`/api/backtest/${id}/trades`)
  },

  getPositions(id: number, date?: string) {
    const qs = date ? `?date=${encodeURIComponent(date)}` : ''
    return api.get(`/api/backtest/${id}/positions${qs}`)
  },

  getAttribution(id: number) {
    return api.get(`/api/backtest/${id}/attribution`)
  },

  deleteBacktest(id: number) {
    return api.delete(`/api/backtest/${id}`)
  },
}
