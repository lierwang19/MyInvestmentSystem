export type PreviewStatus = 'success' | 'warning'
export type PriceBasis = 'raw' | 'qfq_affine' | 'qfq_ratio'
export interface PriceQuote {
    price: number
    price_date: string
    source: string
    is_exact_date: boolean
    age_calendar_days: number
    price_basis: 'raw_close'
}
export interface LatestPreview {
    status: PreviewStatus
    data: Record<string, PriceQuote>
    missing: string[]
    carried_forward: string[]
}
export interface KlineBar { date: string; open: number; high: number; low: number; close: number; volume: number }
export interface KlinePreview {
    status: PreviewStatus
    data: KlineBar[]
    count: number
    metadata: { price_basis: PriceBasis; anchor_date?: string; latest_trade_date?: string }
}
export interface ValuationPreview {
    status: PreviewStatus
    data: { date: string; pb: number | null; pe: number | null; pe_candidate?: number | null; close: number | null }[]
    metadata: { diagnostics: { date: string; missing_reasons: string[] }[] }
}

export class PreviewApiError extends Error {
    readonly status: number
    constructor(status: number) {
        super(status === 409 ? '公司行为暂不支持复权，可选择原价查看。'
            : status === 422 ? '请检查股票代码、日期和价格口径。'
                : status === 503 ? '本地数据暂不可用，请稍后重试。' : '预览请求失败，请稍后重试。')
        this.status = status
    }
}

async function read<T>(path: string, params: Record<string, string>, signal?: AbortSignal): Promise<T> {
    // Same-origin, GET-only preview; no production auth interceptor or source fallback.
    const response = await fetch(`/preview/stocks/${path}?${new URLSearchParams(params)}`, { signal })
    if (!response.ok) throw new PreviewApiError(response.status)
    let payload: unknown
    try { payload = await response.json() } catch { throw new Error('预览服务返回格式异常，请检查预览入口。') }
    if (!payload || typeof payload !== 'object' || !('data' in payload)
        || !('status' in payload) || !['success', 'warning'].includes(String(payload.status))) {
        throw new Error('预览服务返回格式异常，请检查预览入口。')
    }
    return payload as T
}

export const localPreviewService = {
    latest: (code: string, asOf: string, signal?: AbortSignal) =>
        read<LatestPreview>('latest', { codes: code, as_of: asOf }, signal),
    kline: (code: string, asOf: string, basis: PriceBasis, signal?: AbortSignal) =>
        read<KlinePreview>(`kline/${encodeURIComponent(code)}`, { as_of: asOf, price_basis: basis, days: '30' }, signal),
    valuation: (code: string, asOf: string, signal?: AbortSignal) =>
        read<ValuationPreview>(`valuation/${encodeURIComponent(code)}`, { as_of: asOf, days: '1' }, signal),
}

export function displayPreviewNumber(value: number | null | undefined): string {
    return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(2) : '—'
}
