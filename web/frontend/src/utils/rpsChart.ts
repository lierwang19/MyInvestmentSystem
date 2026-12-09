/**
 * O'Neil / Tao Doctor (陶博士2006) RPS chart option builder for ECharts.
 * Supports RPS10 / RPS20 / RPS50 / RPS120 / RPS250 with >= M red highlight overlay.
 */

export type RpsPeriod = 10 | 20 | 50 | 120 | 250

export interface RpsPoint {
  date: string
  rps_10: number | null
  rps_20: number | null
  rps_50: number | null
  rps_120: number | null
  rps_250: number | null
}

export const ALL_RPS_PERIODS: RpsPeriod[] = [10, 20, 50, 120, 250]
export const RPS_THRESHOLD_OPTIONS = [85, 87, 90] as const

export const RPS_PERIOD_META: Record<RpsPeriod, { label: string; field: keyof RpsPoint; color: string }> = {
  10:  { label: 'RPS10',  field: 'rps_10',  color: '#a855f7' },
  20:  { label: 'RPS20',  field: 'rps_20',  color: '#06b6d4' },
  50:  { label: 'RPS50',  field: 'rps_50',  color: '#3b82f6' },
  120: { label: 'RPS120', field: 'rps_120', color: '#22c55e' },
  250: { label: 'RPS250', field: 'rps_250', color: '#94a3b8' },
}

export function buildRpsChartOption(params: {
  dates: string[]
  rpsData: RpsPoint[]
  activePeriods: RpsPeriod[]
  threshold: number
  startValue: number
  endValue: number
  gridLeft?: number
  gridRight?: number
  highlightColor?: string
}) {
  const {
    dates,
    rpsData,
    activePeriods,
    threshold,
    startValue,
    endValue,
    gridLeft = 54,
    gridRight = 20,
    highlightColor = '#ef4444',
  } = params

  const byDate = new Map<string, RpsPoint>()
  for (const row of rpsData) {
    byDate.set(row.date, row)
  }

  const series: any[] = []
  let markLineAttached = false

  for (const p of activePeriods) {
    const meta = RPS_PERIOD_META[p]
    const baseData = dates.map((d) => {
      const rec = byDate.get(d)
      const val = rec ? rec[meta.field] : null
      return typeof val === 'number' && Number.isFinite(val) ? val : null
    })
    const hiData = baseData.map((v) => (v != null && v >= threshold ? v : null))

    const baseSeries: any = {
      name: meta.label,
      type: 'line',
      data: baseData,
      showSymbol: false,
      connectNulls: false,
      lineStyle: { width: 1.5, color: meta.color },
      itemStyle: { color: meta.color },
      z: 2,
    }
    if (!markLineAttached) {
      markLineAttached = true
      baseSeries.markLine = {
        silent: true,
        symbol: 'none',
        data: [
          {
            yAxis: threshold,
            lineStyle: { color: highlightColor, type: 'dashed', width: 1, opacity: 0.7 },
            label: {
              formatter: `M=${threshold}`,
              position: 'insideEndTop',
              color: highlightColor,
              fontSize: 10,
            },
          },
        ],
      }
    }
    series.push(baseSeries)

    // 陶博士公式红线高亮：IF(RPS >= M, RPS, DRAWNULL), LINETHICK2, COLORRED
    series.push({
      name: `${meta.label}_hi`,
      type: 'line',
      data: hiData,
      showSymbol: false,
      connectNulls: false,
      silent: true,
      tooltip: { show: false },
      lineStyle: { width: 2.2, color: highlightColor },
      itemStyle: { color: highlightColor },
      z: 3,
    })
  }

  return {
    animation: false,
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross' },
      formatter: (items: any) => {
        if (!Array.isArray(items) || items.length === 0) return ''
        const dateLabel = items[0].axisValue || ''
        const lines = [`<b>${dateLabel}</b> <span style="opacity:0.65;font-size:11px">RPS 强度 (M=${threshold})</span>`]
        for (const it of items) {
          if (!it.seriesName || String(it.seriesName).endsWith('_hi')) continue
          const v = it.data
          const isStrong = typeof v === 'number' && v >= threshold
          const valHtml =
            v != null
              ? `<span style="${isStrong ? `color:${highlightColor};font-weight:700;` : ''}">${Number(v).toFixed(1)}</span>`
              : '—'
          lines.push(`${it.marker}${it.seriesName}: ${valHtml}`)
        }
        return lines.join('<br/>')
      },
    },
    grid: { left: gridLeft, right: gridRight, top: 14, bottom: 20 },
    xAxis: {
      type: 'category',
      data: dates,
      axisLabel: { show: false },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      name: 'RPS',
      min: 0,
      max: 100,
      interval: 25,
      nameTextStyle: { fontSize: 10 },
      axisLabel: { fontSize: 10 },
    },
    dataZoom: [
      { type: 'inside', startValue, endValue },
    ],
    series,
  }
}
