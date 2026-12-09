<template>
  <!-- 加载态：与页面结构匹配的轻量骨架屏（4 KPI + 左右双卡） -->
  <div v-if="loading && !data" class="dt-wrap">
    <div class="kpi-grid">
      <div v-for="i in 4" :key="'sk-kpi-' + i" class="kpi-card">
        <el-skeleton animated>
          <template #template>
            <el-skeleton-item variant="text" style="width: 45%; height: 12px;" />
            <el-skeleton-item variant="h3" style="width: 70%; height: 26px; margin-top: 12px;" />
            <el-skeleton-item variant="text" style="width: 55%; height: 12px; margin-top: 10px;" />
          </template>
        </el-skeleton>
      </div>
    </div>
    <div class="dual-grid">
      <div class="panel-card">
        <div class="panel-body pad">
          <el-skeleton :rows="7" animated />
        </div>
      </div>
      <div class="panel-card">
        <div class="panel-body pad">
          <el-skeleton :rows="7" animated />
        </div>
      </div>
    </div>
  </div>

  <div v-else-if="data && hasRecords" class="dt-wrap">
    <!-- ══ 顶部 4 枚等宽悬浮 KPI 卡片 ══ -->
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">累计分红总额</div>
        <div class="kpi-value kpi-accent">{{ fmt2(data.total) }}</div>
        <div class="kpi-sub">共 {{ stockCount }} 只股票贡献</div>
      </div>

      <div class="kpi-card">
        <div class="kpi-label">近 12 个月分红</div>
        <div class="kpi-value">{{ fmt2(last12Amount) }}</div>
        <div class="kpi-sub">月均 {{ fmt0(last12Amount / 12) }}</div>
      </div>

      <div class="kpi-card">
        <div class="kpi-label">{{ refYear }} 年已收分红</div>
        <div class="kpi-value">{{ fmt2(currentYearAmount) }}</div>
        <div class="kpi-sub" :title="prevYearTotal > 0 ? `去年全年 ${fmt0(prevYearTotal)}` : undefined">
          {{ prevYearTotal > 0 ? `占去年 ${pctOfPrevYear}% · 去年全年 ${fmt0(prevYearTotal)}` : '去年无分红记录' }}
        </div>
      </div>

      <div class="kpi-card">
        <div class="kpi-label">单月最高分红</div>
        <div class="kpi-value">{{ fmt2(peakMonth.amount) }}</div>
        <div class="kpi-sub">{{ peakMonth.date ? `峰值月份 ${peakMonth.date}` : '暂无单月记录' }}</div>
      </div>
    </div>

    <!-- ══ 左 7 : 右 3 等高悬浮双卡 ══ -->
    <div class="dual-grid">
      <!-- ── 左卡：分红趋势图表 ── -->
      <section class="panel-card">
        <header class="panel-head">
          <h3 class="panel-title">分红趋势</h3>
          <div class="panel-tools">
            <div class="seg" role="tablist" aria-label="趋势维度切换">
              <button type="button" role="tab" class="seg-btn"
                :class="{ 'is-active': dim === 'year' }" :aria-selected="dim === 'year'"
                @click="dim = 'year'">按年</button>
              <button type="button" role="tab" class="seg-btn"
                :class="{ 'is-active': dim === 'month' }" :aria-selected="dim === 'month'"
                @click="dim = 'month'">按月</button>
            </div>
            <div v-if="dim === 'month'" class="seg seg--compact" role="tablist" aria-label="月份范围切换">
              <button type="button" role="tab" class="seg-btn"
                :class="{ 'is-active': monthRange === '24m' }" :aria-selected="monthRange === '24m'"
                @click="monthRange = '24m'">近24月</button>
              <button type="button" role="tab" class="seg-btn"
                :class="{ 'is-active': monthRange === 'all' }" :aria-selected="monthRange === 'all'"
                @click="monthRange = 'all'">全部</button>
            </div>
          </div>
        </header>
        <div class="panel-body chart-body">
          <div ref="chartRef" class="chart-canvas"></div>
        </div>
      </section>

      <!-- ── 右卡：分红贡献排行 ── -->
      <section class="panel-card">
        <header class="panel-head">
          <h3 class="panel-title">分红贡献榜</h3>
          <span class="panel-meta">共 {{ stockCount }} 只</span>
        </header>
        <div class="panel-body rank-body">
          <ul v-if="rankList.length" class="rank-list">
            <li v-for="(row, i) in rankList" :key="row.code || row.name" class="rank-row">
              <span class="rank-badge" :class="i < 3 ? `rank-medal-${i + 1}` : 'rank-plain'">{{ i + 1 }}</span>
              <div class="rank-main">
                <span class="rank-name" :title="row.name">{{ row.name }}</span>
                <span class="rank-bar-track">
                  <span class="rank-bar-fill" :style="{ width: barWidth(row.amount) }"></span>
                </span>
              </div>
              <div class="rank-figures">
                <span class="rank-amount">{{ fmt2(row.amount) }}</span>
                <span class="rank-pct">{{ sharePct(row.amount) }}</span>
              </div>
            </li>
          </ul>
          <p v-else class="rank-empty">暂无分红记录</p>
        </div>
      </section>
    </div>
  </div>

  <el-empty v-else description="暂无分红记录" />
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted, nextTick } from 'vue'
import api from '../api'
import echarts, { type ECharts } from '../utils/echarts'
import { getChartColors, buildAxisCommon, buildTooltipTheme } from '../utils/chartTheme'

const props = defineProps<{
  accountId: string
  active: boolean
}>()

// ── 数据与状态 ──
interface MonthlyPoint { date: string; amount: number; year: string }
interface YearlyPoint { year: string; amount: number }
interface StockPoint { name: string; amount: number; code?: string }

const loading = ref(false)
const data = ref<{ total: number; monthly: MonthlyPoint[]; yearly: YearlyPoint[]; by_stock: StockPoint[] } | null>(null)

const dim = ref<'year' | 'month'>('year')
const monthRange = ref<'24m' | 'all'>('24m')

// ── 格式化 ──
const fmt2 = (v: number) => '¥' + v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const fmt0 = (v: number) => '¥' + Math.round(v).toLocaleString('zh-CN')
// 图表标签：≥1 万用「¥3.62万」，否则完整千分位（绝不重叠）
const fmtWan = (v: number) => (v >= 10000 ? `¥${(v / 10000).toFixed(2)}万` : fmt0(v))

// ── KPI 派生数据 ──
const hasRecords = computed(() => !!data.value && ((data.value.monthly?.length ?? 0) > 0 || (data.value.by_stock?.length ?? 0) > 0))
const stockCount = computed(() => data.value?.by_stock?.length ?? 0)

// "YYYY-MM" 加减月份（跨年安全）
const shiftMonth = (ym: string, delta: number): string => {
  const parts = ym.split('-')
  const idx = Number(parts[0]) * 12 + (Number(parts[1]) - 1) + delta
  return `${Math.floor(idx / 12)}-${String((idx % 12) + 1).padStart(2, '0')}`
}
const nowYm = () => {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`
}

// 修复原 slice(-12) Bug：以「最近 12 个自然月」窗口过滤（终点取系统当月与最新记录月中较晚者）
const last12Amount = computed(() => {
  const monthly = data.value?.monthly ?? []
  const lastPoint = monthly[monthly.length - 1]
  if (!lastPoint) return 0
  const latestYm = lastPoint.date
  const endYm = nowYm() >= latestYm ? nowYm() : latestYm
  const startYm = shiftMonth(endYm, -11)
  return monthly.filter(x => x.date >= startYm && x.date <= endYm).reduce((s, x) => s + x.amount, 0)
})

// 当年（或最新有记录的年份）已收分红，副文案对比上一年全年
const refYear = computed(() => {
  const current = String(new Date().getFullYear())
  const yearly = data.value?.yearly ?? []
  const lastYear = yearly[yearly.length - 1]
  if (!lastYear) return current
  return lastYear.year > current ? lastYear.year : current
})
const yearAmount = (y: string) => (data.value?.yearly ?? []).filter(x => x.year === y).reduce((s, x) => s + x.amount, 0)
const currentYearAmount = computed(() => yearAmount(refYear.value))
const prevYearTotal = computed(() => yearAmount(String(Number(refYear.value) - 1)))
const pctOfPrevYear = computed(() => (prevYearTotal.value > 0 ? ((currentYearAmount.value / prevYearTotal.value) * 100).toFixed(0) : '0'))

// 单月最高分红
const peakMonth = computed<{ date: string; amount: number }>(() => {
  const monthly = data.value?.monthly ?? []
  let best = { date: '', amount: 0 }
  for (const x of monthly) {
    if (x && x.amount > best.amount) best = { date: x.date, amount: x.amount }
  }
  return best
})

// ── 贡献榜派生数据 ──
const rankList = computed<StockPoint[]>(() => data.value?.by_stock ?? [])
const topAmount = computed(() => rankList.value[0]?.amount ?? 0)
const barWidth = (amount: number) => `${topAmount.value > 0 ? Math.max((amount / topAmount.value) * 100, 2) : 0}%`
const sharePct = (amount: number) => {
  const total = data.value?.total ?? 0
  return total > 0 ? `${((amount / total) * 100).toFixed(1)}%` : '—'
}

// ── 图表 ──
const chartRef = ref<HTMLElement | null>(null)
let chart: ECharts | null = null
let resizeObserver: ResizeObserver | null = null
let themeObserver: MutationObserver | null = null

// hex → rgba（供柱体渐变用；非 hex 时原样返回）
const withAlpha = (color: string, alpha: number): string => {
  const hex = /^#([0-9a-f]{6})$/i.exec(color)?.[1]
  if (!hex) return color
  const n = parseInt(hex, 16)
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`
}

const ensureChart = () => {
  if (!chartRef.value || chart) return
  chart = echarts.init(chartRef.value as HTMLDivElement)
  resizeObserver?.disconnect()
  resizeObserver = new ResizeObserver(() => chart?.resize())
  resizeObserver.observe(chartRef.value)
}

const renderChart = () => {
  if (!chart || !data.value) return
  const { textColor, dangerColor } = getChartColors()
  const axisCommon = buildAxisCommon()
  const tooltipTheme = buildTooltipTheme()

  const isYear = dim.value === 'year'
  let categories: string[]
  let values: number[]
  if (isYear) {
    const yearly = data.value.yearly ?? []
    categories = yearly.map(x => x.year)
    values = yearly.map(x => x.amount)
  } else {
    const monthly = data.value.monthly ?? []
    const sliced = monthRange.value === '24m' ? monthly.slice(-24) : monthly
    categories = sliced.map(x => x.date)
    values = sliced.map(x => x.amount)
  }

  const barGradient = {
    type: 'linear' as const, x: 0, y: 0, x2: 0, y2: 1,
    colorStops: [
      { offset: 0, color: withAlpha(dangerColor, 0.9) },
      { offset: 1, color: withAlpha(dangerColor, 0.35) },
    ],
  }

  chart.setOption({
    tooltip: {
      ...tooltipTheme,
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (params: any) => {
        const p = Array.isArray(params) ? params[0] : params
        return `${isYear ? `${p.name} 年` : p.name}<br/>分红金额 <b>${fmt2(Number(p.value) || 0)}</b>`
      },
    },
    grid: { left: '3%', right: '4%', top: isYear ? 40 : 20, bottom: 8, containLabel: true },
    xAxis: {
      type: 'category',
      data: categories,
      ...axisCommon,
      splitLine: { show: false },
      axisLabel: {
        ...axisCommon.axisLabel,
        rotate: !isYear && categories.length > 12 ? 45 : 0,
        hideOverlap: true,
      },
    },
    yAxis: {
      type: 'value',
      ...axisCommon,
      axisLabel: { ...axisCommon.axisLabel, formatter: (v: number) => fmtWan(v) },
    },
    series: [{
      type: 'bar',
      data: values,
      barMaxWidth: 38,
      itemStyle: { borderRadius: [6, 6, 0, 0], color: barGradient },
      // 按年与按月均关闭柱顶常驻文字，避免年份较多时数字重叠，统一靠悬停 tooltip 精确读数
      label: { show: false },
    }],
    textStyle: { color: textColor },
  }, true)
}

// ── 数据获取 ──
const fetchData = async () => {
  if (!props.accountId) return
  loading.value = true
  try {
    const res = await api.get(`/api/analysis/dividends/${props.accountId}`)
    if (res.data.status === 'success') {
      data.value = res.data.data
      loading.value = false
      await nextTick()
      ensureChart()
      renderChart()
    } else {
      data.value = null
      loading.value = false
    }
  } catch (e) {
    console.error(e)
    loading.value = false
  }
}

watch([dim, monthRange], () => renderChart())

// 激活或切换账户时拉取
watch(() => [props.accountId, props.active], ([aid, act]) => {
  if (act && aid) fetchData()
}, { immediate: true })

onMounted(() => {
  // 主题切换时重绘，保证暗/亮双主题图表配色同步
  themeObserver = new MutationObserver(() => renderChart())
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] })
})

onUnmounted(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
  themeObserver?.disconnect()
  themeObserver = null
  if (chart) { chart.dispose(); chart = null }
})
</script>

<style scoped>
.dt-wrap { display: flex; flex-direction: column; gap: 16px; }

/* ══ 悬浮卡片统一设计语言 ══ */
.kpi-card,
.panel-card {
  background: var(--card-bg);
  border: var(--glass-border);
  border-radius: 14px;
  box-shadow: var(--glass-shadow);
}

/* ── 顶部 KPI：4 列等宽，≤1100px 2 列，≤600px 1 列 ── */
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
}
.kpi-card { padding: 18px 20px; min-width: 0; }
.kpi-label {
  font-size: 12px;
  color: var(--text-muted);
  font-weight: 500;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.kpi-value {
  margin-top: 8px;
  font-size: 26px;
  font-weight: 700;
  line-height: 1.25;
  color: var(--text-color);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.kpi-accent { color: var(--danger-color); }
.kpi-sub {
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* ── 左 7 : 右 3 双卡，≤1024px 上下堆叠 ── */
.dual-grid {
  display: grid;
  grid-template-columns: minmax(0, 7fr) minmax(0, 3fr);
  gap: 16px;
  align-items: stretch;
}
.panel-card { display: flex; flex-direction: column; overflow: hidden; }
.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 20px;
  border-bottom: 1px solid var(--border-color);
  flex-shrink: 0;
}
.panel-title { margin: 0; font-size: 15px; font-weight: 600; color: var(--text-color); }
.panel-meta { font-size: 12px; color: var(--text-muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.panel-tools { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }

/* 全站统一胶囊分段器 */
.seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
}
.seg-btn {
  height: 26px;
  display: inline-flex;
  align-items: center;
  padding: 0 11px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}
.seg-btn:hover { color: var(--text-secondary); }
.seg-btn.is-active {
  background: rgba(255, 255, 255, 0.12);
  color: #f8fafc;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
}
.seg--compact .seg-btn { height: 24px; padding: 0 9px; font-size: 11.5px; }

[data-theme="light"] .seg {
  background: rgba(15, 23, 42, 0.045);
}
[data-theme="light"] .seg-btn.is-active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10);
}

/* ── 左卡图表区（与右卡列表区等高，约 440px 总高） ── */
.chart-body { height: 360px; padding: 12px 12px 4px; }
.chart-canvas { width: 100%; height: 100%; }

/* ── 右卡滚动榜单（独立滚动，绝不裁断行内容） ── */
.rank-body { height: 360px; padding: 8px 12px; overflow-y: auto; scrollbar-width: thin; }
.panel-body.pad { padding: 20px; }
.rank-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 2px; }
.rank-row {
  display: grid;
  grid-template-columns: 26px minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 8px 8px;
  border-radius: 8px;
  transition: background 0.15s ease;
}
.rank-row:hover { background: var(--card-bg-hover); }

.rank-badge {
  width: 22px;
  height: 22px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 7px;
  font-size: 11px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
/* 前三名柔和金 / 银 / 铜微底徽标 */
.rank-medal-1 { background: rgba(255, 201, 64, 0.16); color: #f5b301; }
.rank-medal-2 { background: rgba(148, 163, 184, 0.16); color: #9aa7b8; }
.rank-medal-3 { background: rgba(205, 127, 50, 0.16); color: #cd7f32; }
.rank-plain { background: transparent; color: var(--text-muted); font-weight: 500; }

.rank-main { min-width: 0; display: flex; flex-direction: column; gap: 5px; }
.rank-name {
  font-size: 13px;
  color: var(--text-color);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.rank-bar-track {
  display: block;
  height: 4px;
  border-radius: 2px;
  background: rgba(148, 163, 184, 0.14);
  overflow: hidden;
}
.rank-bar-fill {
  display: block;
  height: 100%;
  border-radius: 2px;
  background: linear-gradient(90deg, color-mix(in srgb, var(--primary-color) 45%, transparent), var(--primary-color));
  transition: width 0.3s ease;
}

.rank-figures { display: flex; flex-direction: column; align-items: flex-end; gap: 2px; flex-shrink: 0; }
.rank-amount { font-size: 13px; font-weight: 600; color: var(--text-color); font-variant-numeric: tabular-nums; white-space: nowrap; }
.rank-pct { font-size: 10.5px; color: var(--text-muted); font-variant-numeric: tabular-nums; }

.rank-empty { margin: 24px 0; text-align: center; font-size: 13px; color: var(--text-muted); }

/* ── 响应式断点 ── */
@media (max-width: 1100px) {
  .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 1024px) {
  .dual-grid { grid-template-columns: minmax(0, 1fr); }
}
@media (max-width: 600px) {
  .kpi-grid { grid-template-columns: minmax(0, 1fr); }
  .chart-body, .rank-body { height: 320px; }
}
</style>
