/**
 * Shared stock status helpers (e.g. delisted detection across holdings/archived/T-trading/stock-pool).
 */
export function isDelistedStock(
  stock: { name?: string | null; stock_name?: string | null; is_delisted?: boolean; status?: string | null } | null | undefined
): boolean {
  if (!stock) return false
  if (stock.is_delisted || stock.status === 'D') return true
  const name = String(stock.name || stock.stock_name || '').trim()
  if (!name) return false
  return /退市|退[AB]?$/i.test(name)
}
