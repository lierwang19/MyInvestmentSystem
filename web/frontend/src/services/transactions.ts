/**
 * Transactions API service
 */
import api from '../api'

export interface TransactionPayload {
    ts_code: string
    name: string
    trans_type: 'BUY' | 'SELL' | 'DIVIDEND' | 'SPLIT' | 'RIGHTS' | 'DIVIDEND_TAX' | 'TRANSFER_OUT'
    price: number
    amount: number
    date: string
    fee?: number
    stamp_tax?: number
    buy_pb?: number
    remarks?: string
    price_currency?: string
    fx_rate?: number
    share_basis?: number
    fee_source?: 'estimated' | 'confirmed'
    allow_duplicate?: boolean
    client_request_id?: string
}

export interface TransactionRecord {
    id: number
    account_id: string
    ts_code: string
    name: string
    trans_type: string
    price: number
    amount: number
    total_amt: number
    fee: number
    stamp_tax: number
    date: string
    remarks?: string | null
    price_currency?: string | null
    fx_rate?: number | null
    fee_source?: 'estimated' | 'confirmed'
    est_fee?: number | null
    est_stamp_tax?: number | null
    created_at?: string
}

export const transactionsService = {
    getByAccount: (accountId: string, tsCode?: string) => {
        const params = tsCode ? { ts_code: tsCode } : {}
        return api.get(`/api/transactions/${encodeURIComponent(accountId)}`, { params })
    },
    create: (accountId: string, data: TransactionPayload) =>
        api.post(`/api/transactions/${encodeURIComponent(accountId)}`, data),
    deleteById: (id: number) =>
        api.delete(`/api/transactions/${id}`),
    getStockSummary: (accountId: string, tsCode: string) =>
        api.get(`/api/stock-summary/${encodeURIComponent(accountId)}/${encodeURIComponent(tsCode)}`),
    updateHoldingCost: (accountId: string, tsCode: string, costPrice: number, totalCost: number) =>
        api.put(`/api/holdings/${encodeURIComponent(accountId)}/${encodeURIComponent(tsCode)}/cost`, { cost_price: costPrice, total_cost: totalCost }),

    // Archive endpoints
    getArchivedHoldings: (accountId: string) =>
        api.get(`/api/archived/${encodeURIComponent(accountId)}`),
    archiveHolding: (accountId: string, tsCode: string, stockName?: string) =>
        api.post(`/api/archived/${encodeURIComponent(accountId)}`, { ts_code: tsCode, stock_name: stockName }),
    addManualArchive: (accountId: string, data: Record<string, unknown>) =>
        api.post(`/api/archived/${encodeURIComponent(accountId)}/manual`, data),
    updateArchived: (accountId: string, id: number, data: Record<string, unknown>) =>
        api.put(`/api/archived/${encodeURIComponent(accountId)}/${id}`, data),
}
