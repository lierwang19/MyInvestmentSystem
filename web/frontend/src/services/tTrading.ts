/**
 * T-Trading (做T分析) API service
 * Supports BUY (买入分析) and SELL (卖出分析) dual-mode
 */
import api from '../api'

export const tTradingService = {
    getItems: (accountId: string, side: string = 'BUY', days?: number) =>
        api.get(`/api/t-trading/${encodeURIComponent(accountId)}`, {
            params: days != null ? { side, days } : { side },
        }),

    importDays: (accountId: string, days: number, side: string = 'BUY') =>
        api.post(`/api/t-trading/${encodeURIComponent(accountId)}/import`, { days, side }),

    importOne: (accountId: string, transaction_id: number, side: string = 'BUY') =>
        api.post(`/api/t-trading/${encodeURIComponent(accountId)}/import-one`, { transaction_id, side }),

    deleteItem: (itemId: number) =>
        api.delete(`/api/t-trading/${itemId}`),

    clearAll: (accountId: string, side?: string) =>
        api.delete(`/api/t-trading/${encodeURIComponent(accountId)}/clear`, { params: side ? { side } : {} }),
}
