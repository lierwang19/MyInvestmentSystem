import api from '../api'

export type RpsStrategyKey =
  | 'daily_watch_v3'
  | 'train_track'
  | 'blue_diamond'
  | 'resonance'
  | 'redline'

export interface RpsStrategyMeta {
  key: RpsStrategyKey
  name: string
  subtitle: string
  formula: string
}

export interface RpsScreenerItem {
  ts_code: string
  name: string
  industry_l1: string
  industry: string
  latest: number
  pb: number | null
  pe_ttm: number | null
  roe_ttm: number | null
  rps_10: number | null
  rps_20: number | null
  rps_50: number | null
  rps_120: number | null
  rps_250: number | null
  rps_sum: number | null
  pct_to_1y_high: number
  turnover_pct: number | null
  matched_tags: string[]
  in_watchlist: boolean
  is_held: boolean
}

export const rpsScreenerService = {
  screen: (params: { strategy: RpsStrategyKey; threshold: number; account_id?: string | null }) =>
    api.get('/api/rps-screener', { params }),
  refresh: () => api.post('/api/rps-screener/refresh', {}, { timeout: 120000 }),
}
