export interface BrokerRateConfig {
  commission_rate: number
  min_commission: number
  stamp_tax_rate: number
  transfer_fee_rate: number
}

export const DEFAULT_BROKER_RATES: BrokerRateConfig = {
  commission_rate: 0.0003,
  min_commission: 5.0,
  stamp_tax_rate: 0.001,
  transfer_fee_rate: 0.00002,
}

const EXEMPT_STAMP_TRANSFER_PREFIXES = [
  '110', '111', '113', '118', '123', '127', '128',
  '51', '52', '56', '58', '159', '16',
]

/**
 * 对齐 Python `round(x, 2)`：基于 IEEE 754 float64 真实十进制展开做 2 位半偶舍入，
 * 确保 `1000 * 0.000025`（0.02500000000000000139 -> 0.03）、`0.015`（0.014999... -> 0.01）等边界与后端逐分一致。
 */
export function round2HalfToEven(n: number): number {
  if (!Number.isFinite(n)) return 0
  const sign = n < 0 ? -1 : 1
  const abs = Math.abs(n)
  if (abs >= 1e14) return Math.round(n * 100) / 100
  const fixed = abs.toFixed(20)
  const [intPart, fracPart = ''] = fixed.split('.')
  const cents = Number(intPart + fracPart.slice(0, 2))
  const tail = fracPart.slice(2)
  const half = '5' + '0'.repeat(Math.max(0, tail.length - 1))
  let outCents = cents
  if (tail > half || (tail === half && cents % 2 === 1)) {
    outCents += 1
  }
  return (sign * outCents) / 100
}

function round2(n: number): number {
  return round2HalfToEven(n)
}

function validNonNeg(v: unknown, fallback: number): number {
  if (v === null || v === undefined || v === '') return fallback
  const n = typeof v === 'number' ? v : Number(v)
  return Number.isFinite(n) && n >= 0 ? n : fallback
}

/** 保留合法的 0 费率配置（禁止用 || 吞掉 0 费率） */
export function normalizeBrokerRates(raw?: Partial<BrokerRateConfig> | null): BrokerRateConfig {
  return {
    commission_rate: validNonNeg(raw?.commission_rate, DEFAULT_BROKER_RATES.commission_rate),
    min_commission: validNonNeg(raw?.min_commission, DEFAULT_BROKER_RATES.min_commission),
    stamp_tax_rate: validNonNeg(raw?.stamp_tax_rate, DEFAULT_BROKER_RATES.stamp_tax_rate),
    transfer_fee_rate: validNonNeg(raw?.transfer_fee_rate, DEFAULT_BROKER_RATES.transfer_fee_rate),
  }
}

/** 可转债 / 场内 ETF / LOF 判定：仅 .SH/.SZ 且 6 位代码命中豁免前缀，免印花税与过户费 */
export function isExemptStampAndTransfer(tsCode: string): boolean {
  const code = String(tsCode || '').trim().toUpperCase()
  const dotIdx = code.indexOf('.')
  if (dotIdx <= 0) return false
  const base = code.slice(0, dotIdx)
  const suffix = code.slice(dotIdx + 1)
  if (suffix !== 'SH' && suffix !== 'SZ') return false
  return base.length === 6 && EXEMPT_STAMP_TRANSFER_PREFIXES.some((p) => base.startsWith(p))
}

export interface TradeFeeEstimateInput {
  tsCode?: string
  transType: 'BUY' | 'SELL' | 'SPLIT' | 'RIGHTS' | 'DIVIDEND' | 'DIVIDEND_TAX' | string
  price: number
  amount: number
  fxRate?: number
  rates?: Partial<BrokerRateConfig> | null
}

export interface TradeFeeEstimate {
  totalAmt: number
  commission: number
  transferFee: number
  fee: number
  stampTax: number
  netTotal: number
  exemptStampAndTransfer: boolean
}

export function estimateTradeFees(input: TradeFeeEstimateInput): TradeFeeEstimate {
  const fxRate = Number.isFinite(input.fxRate) && (input.fxRate as number) > 0 ? (input.fxRate as number) : 1
  const price = Number.isFinite(input.price) ? input.price : 0
  const amount = Number.isFinite(input.amount) ? Math.abs(input.amount) : 0
  const totalAmt = round2(Math.abs(price * amount) * fxRate)
  const tsCode = String(input.tsCode || '').trim().toUpperCase()
  const exemptStampAndTransfer = isExemptStampAndTransfer(tsCode)
  const isHk = tsCode.endsWith('.HK')

  if (totalAmt <= 0 || (input.transType !== 'BUY' && input.transType !== 'SELL')) {
    return {
      totalAmt,
      commission: 0,
      transferFee: 0,
      fee: 0,
      stampTax: 0,
      netTotal: totalAmt,
      exemptStampAndTransfer,
    }
  }

  const rates = normalizeBrokerRates(input.rates)
  const transferFee = isHk || exemptStampAndTransfer ? 0 : totalAmt * rates.transfer_fee_rate
  const commission = Math.max(totalAmt * rates.commission_rate, rates.min_commission)
  const fee = round2(commission + transferFee)
  const stampTax = input.transType === 'SELL' && !exemptStampAndTransfer ? round2(totalAmt * rates.stamp_tax_rate) : 0
  const netTotal = input.transType === 'BUY' ? round2(totalAmt + fee) : round2(totalAmt - fee - stampTax)

  return {
    totalAmt,
    commission: round2(commission),
    transferFee: round2(transferFee),
    fee,
    stampTax,
    netTotal,
    exemptStampAndTransfer,
  }
}
