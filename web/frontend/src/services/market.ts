/**
 * Market data API service
 */
import api from '../api'

export const marketService = {
    getCurrentStatus: () => api.get('/api/market/current'),
    getAggregateHistory: (limit = 260) => api.get('/api/market/aggregate/history', { params: { limit } }),
    getMonthlyHistory: (years = 5) => api.get('/api/market/monthly', { params: { years } }),
    syncMarketData: (startDate?: string) => api.post('/api/market/sync', null, { params: { start_date: startDate } }),
    getAccountsSummary: () => api.get('/api/market/accounts-summary'),
    getTargetPosition: () => api.get('/api/market/target-position'),
    searchStocks: (q: string) => api.get('/api/market/search', { params: { q } }),
    getStockInfo: (tsCode: string) => api.get(`/api/stocks/info/${encodeURIComponent(tsCode)}`),
    getStockValuation: (tsCode: string) => api.get(`/api/stocks/valuation/${encodeURIComponent(tsCode)}`),
    getStockKline: (tsCode: string, days = 252) => api.get(`/api/stocks/kline/${encodeURIComponent(tsCode)}`, { params: { days } }),
}
