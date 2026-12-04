import api from '../api'

export type ValuationLevel = 'l1' | 'l2'
export type ValuationMetric = 'pb' | 'pe'
export type ValuationWindow = 3 | 5 | 10 | 15 | 20

export interface IndustryValuationItem {
  level: ValuationLevel
  industry: string
  parent_l1: string
  anchor_key: string
  sample_days: number
  stock_count: number
  pb_current: number | null
  pb_p0: number | null
  pb_p10: number | null
  pb_p20: number | null
  pb_p50: number | null
  pb_p80: number | null
  pb_pct: number | null
  pb_anchor: number | null
  pb_anchor_source: 'explicit' | 'fallback' | 'default' | null
  pb_anchor_key?: string | null
  pb_anchor_fallback_source?: string | null
  pb_vs_anchor_pct: number | null
  pe_current: number | null
  pe_p0: number | null
  pe_p10: number | null
  pe_p20: number | null
  pe_p50: number | null
  pe_p80: number | null
  pe_pct: number | null
  pe_anchor: number | null
  pe_anchor_source: 'explicit' | 'fallback' | 'default' | null
  pe_anchor_key?: string | null
  pe_anchor_fallback_source?: string | null
  pe_vs_anchor_pct: number | null
}

export interface IndustryValuationSummaryResponse {
  level: ValuationLevel
  window_years: ValuationWindow
  asof_date: string
  expected_asof_date?: string | null
  asof_stale?: boolean
  stale_reason?: string | null
  asof_missing?: boolean
  available_factors?: string[]
  updated_at: string
  pb_anchor_default: number
  pe_anchor_default: number
  config_hash?: string
  items: IndustryValuationItem[]
}

export interface IndustryValuationHistoryPoint {
  trade_date: string
  pb: number | null
  pe: number | null
  pb_count: number
  pe_count: number
}

export interface IndustryValuationHistoryResponse {
  level: ValuationLevel
  industry: string
  parent_l1: string
  anchor_key: string
  window_years: ValuationWindow
  asof_date: string
  expected_asof_date?: string | null
  asof_stale?: boolean
  stale_reason?: string | null
  asof_missing?: boolean
  available_factors?: string[]
  config_hash?: string
  summary: {
    stock_count: number
    sample_days: number
    pb_current: number | null
    pb_p0: number | null
    pb_p10: number | null
    pb_p20: number | null
    pb_p50: number | null
    pb_p80: number | null
    pb_pct: number | null
    pb_anchor: number | null
    pe_current: number | null
    pe_p0: number | null
    pe_p10: number | null
    pe_p20: number | null
    pe_p50: number | null
    pe_p80: number | null
    pe_pct: number | null
    pe_anchor: number | null
  } | null
  series: IndustryValuationHistoryPoint[]
}

export const industryValuationService = {
  getSummary: (level: ValuationLevel, window: ValuationWindow) =>
    api.get<{ status: string; data: IndustryValuationSummaryResponse }>('/api/industry-valuation/summary', {
      params: { level, window },
    }),
  getHistory: (level: ValuationLevel, industry: string, window: ValuationWindow) =>
    api.get<{ status: string; data: IndustryValuationHistoryResponse }>('/api/industry-valuation/history', {
      params: { level, industry, window },
    }),
  refresh: () =>
    api.post<{ status: string; message: string; data: any }>('/api/industry-valuation/refresh'),
  applyAnchor: (anchor_key: string, metric: 'pb' | 'pe_ttm', value: number, expected_hash?: string) =>
    api.put<{
      status: string
      message: string
      data?: { anchor_key?: string; metric?: 'pb' | 'pe_ttm'; value?: number; config_hash?: string }
    }>('/api/industry-valuation/apply-anchor', {
      anchor_key,
      metric,
      value,
      ...(expected_hash ? { expected_hash } : {}),
    }),
}
