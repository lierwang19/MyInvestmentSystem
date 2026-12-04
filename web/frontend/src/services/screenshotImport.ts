/**
 * Screenshot Import Service — 截图识别导入交易
 */
import api from '../api'

export interface ParsedTransaction {
  row_index: number
  trans_type: string
  stock_name: string
  ts_code: string | null
  matched_name: string | null
  match_status: 'matched' | 'unmatched' | 'ambiguous' | 'cache_unavailable'
  duplicate_status: 'new' | 'maybe_duplicate' | 'pending_basis' | 'duplicate' | 'unknown'
  matched_db_id?: number | null
  matched_db_basis_unknown?: boolean
  candidates?: { ts_code: string; name: string; industry: string }[]
  ocr_price: number
  ocr_quantity: number
  ocr_total: number
  api_price: number
  api_amount: number
  date: string
  time: string
  batch_occurrence_index?: number
  batch_sig_hash?: string
}

export interface ParseSummary {
  total: number
  matched: number
  unmatched: number
  ambiguous: number
  duplicates: number
  pending_basis?: number
  errors: number
}

export interface ImportTransactionItem {
  row_index?: number
  ts_code: string
  name: string
  trans_type: string
  price: number
  amount: number
  date: string
  time: string
  batch_occurrence_index?: number
  batch_sig_hash?: string
  share_basis?: number
  matched_db_id?: number | null
  allow_duplicate?: boolean
}

export interface ParseResponse {
  status: string
  preview_id?: string
  detected_year?: number | null
  applied_year?: number
  detected_account?: { id: string; name: string } | null
  account_mismatch?: boolean
  data: ParsedTransaction[]
  preview_duplicates?: ImportTransactionItem[]
  summary: ParseSummary
}

export const screenshotImportService = {
  parse(file: File | Blob, year?: number, accountId?: string, yearExplicit?: boolean) {
    const formData = new FormData()
    formData.append('file', file)
    if (year != null) formData.append('year', String(year))
    if (accountId) formData.append('account_id', accountId)
    if (yearExplicit) formData.append('year_explicit', 'true')
    // OCR + 代码匹配整页截图耗时常超过全局 30s 默认超时，显式放宽到 5 分钟
    return api.post<ParseResponse>(
      '/api/screenshot/parse',
      formData,
      { headers: { 'Content-Type': 'multipart/form-data' }, timeout: 300000 }
    )
  },

  importTrades(
    accountId: string,
    transactions: ImportTransactionItem[],
    excludedDuplicates: ImportTransactionItem[] = [],
    previewId?: string,
  ) {
    return api.post(`/api/screenshot/import/${encodeURIComponent(accountId)}`, {
      transactions,
      excluded_duplicates: excludedDuplicates,
      preview_id: previewId,
    })
  },
}
