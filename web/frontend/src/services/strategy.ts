import api from '../api'
import { notifyStrategyChanged } from './holdings'

export interface Strategy {
  id: string
  name: string
  description: string
  strategy_type: string
  selector_type: string
  allocator_type: string
  status: string
  config_path: string
  created_at: string
  updated_at: string
}

export interface StrategySellLowThreshold {
  rise_pct: number
  sell_ratio: number
}

export interface StrategySellPbThreshold {
  buy_pb_max: number
  rise_pct: number
  sell_ratio: number
}

export interface StrategyConfigObject {
  strategy?: {
    id?: string
    name?: string
    type?: string
    description?: string
  }
  buy_rules: {
    entry: {
      max_pb: number
      max_pe: number
      market_pb_halt: number
      min_score?: number | null
    }
    batch: {
      high_pb_threshold: number
      high_pb_drop_pct: number
      low_pb_drop_pct: number
    }
    position_limits: {
      max_industry_pct: number
      max_total_position_pct: number
      min_portfolio_count: number
    }
  }
  sell_rules: {
    method: 'from_1y_low' | 'from_buy_pb'
    from_1y_low: {
      thresholds: StrategySellLowThreshold[]
    }
    from_buy_pb: {
      thresholds: StrategySellPbThreshold[]
    }
  }
  other_rules: {
    no_stop_loss: boolean
    no_chase_rise: boolean
    max_chase_rise_pct?: number
    reinvest_sell_proceeds: boolean
  }
}

export interface LinkedGlobalParams {
  pb_bottom: number
  pb_average: number
  max_position_pct: number
  min_total_score: number
  pb_anchor_count: number
  pe_anchor_count: number
  market_pb: number | null
  market_pb_date: string | null
}

export interface StrategyRunMeta {
  strategy_name?: string
  account_id?: string | null
  account_name?: string
  data_date?: string
  market_pb?: number | null
  market_pb_halt?: number
  market_halted?: boolean
  market_pb_source?: string
  max_industry_pct?: number
  max_total_position_pct?: number
  total_assets?: number
  cash_balance?: number
  holding_count?: number
  position_pct?: number
  projected_position_pct?: number
  buy_amount?: number
  sell_amount?: number
  total_signals?: number
  total_evaluated?: number
  buy_candidates?: number
  sell_candidates?: number
  hold_signals?: number
  buy_decisions?: number
  sell_decisions?: number
  blocked_decisions?: number
}

export interface StrategySignal {
  id: number
  run_id: number
  ts_code: string
  name: string
  industry: string
  signal: string
  score: number | null
  pb: number | null
  pe_ttm: number | null
  pb_anchor: number | null
  pb_ratio: number | null
  rise_from_1y_low_pct: number | null
  reason_code: string
  reason_text: string
  explain?: Record<string, any>
}

export interface StrategyDecision {
  id: number
  run_id: number
  ts_code: string
  name: string
  industry: string
  action: 'BUY' | 'SELL' | 'NO_ACTION' | string
  quantity: number
  reason_code: string
  reason_text: string
  blocked_by: string | null
  current_price: number
  target_amount: number
  industry_position_pct: number
  total_position_pct: number
  explain?: Record<string, any>
  priority: number
  status?: 'pending' | 'executed' | 'dismissed'
  updated_at?: string | null
}

export interface StrategyRun {
  id: number
  strategy_id: string
  account_id?: string | null
  run_date: string
  run_type: string
  signal_count: number
  decision_count: number
  status: string
  error_msg: string | null
  meta?: StrategyRunMeta
  created_at: string
}

export interface WatchlistAiDiagnosisItem {
  ts_code: string
  name?: string
  industry_l1?: string
  price?: number | null
  pb?: number | null
  pe_ttm?: number | null
  roe_ttm?: number | null
  score?: number | null
  risk_level?: string | null
  /** 相对添加参考价涨跌幅（%），缺失添加价或现价时为 null */
  change_from_added_pct: number | null
  is_held: boolean
  note?: string | null
}

export interface StockPoolAiDiagnosisItem {
  ts_code: string
  name?: string
  industry_l1?: string
  score?: number | null
  latest?: number | null
  pb?: number | null
  pe?: number | null
  roe_ttm?: number | null
  rise_from_1y_low_pct?: number | null
  risk_level?: string | null
  debt_ratio_pct?: number | null
  goodwill_intangibles_pct?: number | null
  pledge_ratio_pct: number | null
  is_held: boolean
  in_watchlist: boolean
  /** 选中账户下该一级行业实际持股只数，未选账户时为 null */
  l1_holding_count: number | null
}

export const strategyService = {
  listStrategies() {
    return api.get('/api/strategy/list')
  },

  cloneStrategy(payload: { source_id: string; new_id: string; name: string; description?: string }) {
    return api.post('/api/strategy/clone', payload)
  },

  updateStrategyMeta(strategyId: string, payload: { name?: string; description?: string; status?: 'active' | 'paused' }) {
    return api.patch(`/api/strategy/${strategyId}`, payload)
  },

  deleteStrategy(strategyId: string) {
    return api.delete(`/api/strategy/${strategyId}`)
  },

  getConfig(strategyId: string) {
    return api.get(`/api/strategy/${strategyId}/config`)
  },

  updateConfig(
    strategyId: string,
    payload: string | { config?: StrategyConfigObject; config_yaml?: string; expected_hash?: string },
  ) {
    const body = typeof payload === 'string' ? { config_yaml: payload } : payload
    return api.put(`/api/strategy/${strategyId}/config`, body).then((res) => {
      if (!res?.data?.status || res.data.status === 'success') {
        notifyStrategyChanged()
      }
      return res
    })
  },

  rollbackConfig(strategyId: string, mode: 'backup' | 'default' = 'backup', expectedHash?: string) {
    return api.post(`/api/strategy/${strategyId}/rollback`, {
      mode,
      ...(expectedHash ? { expected_hash: expectedHash } : {}),
    }).then((res) => {
      if (!res?.data?.status || res.data.status === 'success') {
        notifyStrategyChanged()
      }
      return res
    })
  },

  previewConfig(strategyId: string, config: StrategyConfigObject, accountId?: string) {
    return api.post(`/api/strategy/${strategyId}/preview`, {
      config,
      account_id: accountId || undefined,
    })
  },

  runStrategy(strategyId: string, accountId?: string) {
    const params = accountId ? `?account_id=${encodeURIComponent(accountId)}` : ''
    return api.post(`/api/strategy/${strategyId}/run${params}`)
  },

  getSignals(strategyId: string, accountId?: string, runId?: number, signal?: string) {
    const params = new URLSearchParams()
    if (accountId) params.set('account_id', accountId)
    if (runId) params.set('run_id', String(runId))
    if (signal) params.set('signal', signal)
    const qs = params.toString() ? `?${params.toString()}` : ''
    return api.get(`/api/strategy/${strategyId}/signals${qs}`)
  },

  getDecisions(strategyId: string, accountId?: string, runId?: number) {
    const params = new URLSearchParams()
    if (accountId) params.set('account_id', accountId)
    if (runId) params.set('run_id', String(runId))
    const qs = params.toString() ? `?${params.toString()}` : ''
    return api.get(`/api/strategy/${strategyId}/decisions${qs}`)
  },

  updateDecisionStatus(decisionId: number, status: 'pending' | 'executed' | 'dismissed') {
    return api.patch(`/api/strategy/decisions/${decisionId}`, { status })
  },

  getRuns(strategyId: string, accountId?: string, limit = 20) {
    const params = new URLSearchParams()
    if (accountId) params.set('account_id', accountId)
    params.set('limit', String(limit))
    return api.get(`/api/strategy/${strategyId}/runs?${params.toString()}`)
  },

  inspectAccount(
    accountId: string,
    params?: {
      max_industry_pct?: number | null
      max_total_pos_pct?: number | null
      min_roe_buy?: number
      min_roe_add?: number
    },
  ) {
    const cleanParams: Record<string, any> = {}
    if (params?.max_industry_pct != null) cleanParams.max_industry_pct = params.max_industry_pct
    if (params?.max_total_pos_pct != null) cleanParams.max_total_pos_pct = params.max_total_pos_pct
    if (params?.min_roe_buy != null) cleanParams.min_roe_buy = params.min_roe_buy
    if (params?.min_roe_add != null) cleanParams.min_roe_add = params.min_roe_add
    return api.get(`/api/strategy/inspect/${encodeURIComponent(accountId)}`, { params: cleanParams })
  },

  diagnoseAccountAi(
    accountId: string,
    params?: {
      max_industry_pct?: number | null
      max_total_pos_pct?: number | null
      min_roe_buy?: number
      min_roe_add?: number
      expected_snapshot_hash?: string | null
    },
  ) {
    const cleanParams: Record<string, any> = {}
    if (params?.max_industry_pct != null) cleanParams.max_industry_pct = params.max_industry_pct
    if (params?.max_total_pos_pct != null) cleanParams.max_total_pos_pct = params.max_total_pos_pct
    if (params?.min_roe_buy != null) cleanParams.min_roe_buy = params.min_roe_buy
    if (params?.min_roe_add != null) cleanParams.min_roe_add = params.min_roe_add
    if (params?.expected_snapshot_hash) cleanParams.expected_snapshot_hash = params.expected_snapshot_hash
    return api.post(`/api/strategy/inspect/${encodeURIComponent(accountId)}/ai-diagnose`, {}, { params: cleanParams, timeout: 135000 })
  },

  diagnoseWatchlistAi(payload: {
    account_id?: string | null
    filter_summary?: string
    total_count?: number
    sort_summary?: string
    items: WatchlistAiDiagnosisItem[]
  }) {
    return api.post('/api/strategy/ai-diagnose/watchlist', payload, { timeout: 135000 })
  },

  diagnoseStockPoolAi(payload: {
    account_id?: string | null
    filter_summary?: string
    total_count?: number
    sort_summary?: string
    items: StockPoolAiDiagnosisItem[]
  }) {
    return api.post('/api/strategy/ai-diagnose/stock-pool', payload, { timeout: 135000 })
  },
}
