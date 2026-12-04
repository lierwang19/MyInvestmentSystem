/**
 * Settings API service
 */
import api from '../api'

export interface ScoringTierItem {
    delta: number
    score: number
}

export interface ScoringBucketItem {
    max: number
    score: number
}

export interface IndustryAnchorChild {
    l2: string
    anchor_key: string
    pb_anchor: number
    pb_source: 'explicit' | 'fallback' | 'default'
    pb_matched_key?: string | null
    pb_fallback_source?: string | null
    pe_anchor: number
    pe_source: 'explicit' | 'fallback' | 'default'
    pe_matched_key?: string | null
    pe_fallback_source?: string | null
}

export interface IndustryAnchorGroup {
    l1: string
    children: IndustryAnchorChild[]
}

export interface ScoringConfigData {
    weights: {
        pb: number
        pe_ttm: number
        distance_from_1y_low: number
    }
    min_total_score: number
    pb: {
        anchor_default: number
        tiers: ScoringTierItem[]
        else_score: number
        anchors_by_industry: Record<string, number>
    }
    pe_ttm: {
        anchor_default: number
        tiers: ScoringTierItem[]
        else_score: number
        anchors_by_industry: Record<string, number>
    }
    distance_from_1y_low: {
        buckets: ScoringBucketItem[]
        else_score: number
    }
    negatives: {
        treat_missing_as_pass: boolean
        debt_ratio_condition: 'below_industry_median' | 'disabled' | string
        goodwill_max_pct: number
        pledge_max_pct: number
    }
    exclusions: {
        exclude_if_st_in_name: boolean
        min_price: number
        min_market_cap: number
    }
    major_events_keywords: string[]
    industries: IndustryAnchorGroup[]
    industry_warning: string
    config_hash?: string
}

export type ScoringConfigUpdatePayload = Omit<ScoringConfigData, 'industries' | 'industry_warning' | 'config_hash'> & {
    expected_hash?: string
}

export interface FxRatePoint {
    trade_date: string
    buy: number | null
    sell: number | null
    mid: number
    updated_at: string | null
}

export interface FxRatesStatus {
    pair: string
    effective_rate: number
    source: string
    total_days: number
    latest_settle: FxRatePoint | null
    latest_ref: FxRatePoint | null
    synced_rows?: number
}

export const settingsService = {
    getAll: () => api.get('/api/settings'),
    get: (key: string, config?: any) => api.get(`/api/settings/${key}`, config),
    update: (key: string, value: string) => api.put(`/api/settings/${key}`, { value }),
    updateAll: (settings: Record<string, string>) => api.put('/api/settings', { settings }),
    getScoringConfig: () => api.get<{ status: string; data: ScoringConfigData }>('/api/settings/scoring-config'),
    updateScoringConfig: (payload: ScoringConfigUpdatePayload) =>
        api.put<{ status: string; message: string }>('/api/settings/scoring-config', payload),
    getFxRatesStatus: () => api.get<{ status: string; data: FxRatesStatus }>('/api/settings/fx-rates/status'),
    syncFxRates: () => api.post<{ status: string; message: string; data: FxRatesStatus }>('/api/settings/fx-rates/sync'),
}
