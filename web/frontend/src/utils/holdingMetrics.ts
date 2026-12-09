export function riseFromLow(price: number | null | undefined, low: number | null | undefined): number | null {
  if (price == null || low == null || !Number.isFinite(price) || !Number.isFinite(low) || price <= 0 || low === 0) return null
  return Math.round((price - low) / Math.abs(low) * 10000) / 100
}

export function lowUnavailableReason(low: number | null | undefined): string {
  return low != null && Number.isFinite(low) && low === 0
    ? '复权低点为零，无法计算相对上涨幅度'
    : '历史低点暂不可用'
}

export function orderSnapshotHoldings<T extends { ts_code: string }>(previous: T[], next: T[]): T[] {
  const incoming = new Map(next.map(row => [row.ts_code, row]))
  const ordered: T[] = []
  for (const row of previous) {
    const updated = incoming.get(row.ts_code)
    if (updated) { ordered.push(updated); incoming.delete(row.ts_code) }
  }
  return [...ordered, ...incoming.values()]
}
