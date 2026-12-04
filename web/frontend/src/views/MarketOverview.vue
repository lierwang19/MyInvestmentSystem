<template>
  <div class="market-overview">
    <!-- ── ZONE 1: 市场信号灯 ── -->
    <div class="stat-card accent-blue signal-card animate-in animate-in-delay-1">
      <div class="card-header">
        <span class="signal-dot-wrap">
          <span class="signal-dot" :class="signalLevel"></span>
        </span>
        <span>市场信号</span>
        <el-tag v-if="marketData.pb != null || marketData.status === 'blocked' || marketData.stale" size="small" :type="signalTagType" style="margin-left:auto">
          {{ signalLabel }}
        </el-tag>
        <span v-else-if="marketLoading" class="signal-placeholder">加载中...</span>
        <el-button v-else link size="small" @click="fetchMarketData">获取失败，重试</el-button>
        <el-button v-if="!marketLoading && (marketData.pb != null || marketData.status === 'blocked')" link size="small" class="signal-refresh" @click="fetchMarketData">刷新</el-button>
        <el-popover
          v-if="marketData.trade_date"
          placement="bottom-end"
          :width="420"
          trigger="click"
          popper-class="methodology-popover"
        >
          <template #reference>
            <el-button link size="small" class="methodology-trigger" title="口径与统计说明" aria-label="口径与统计说明">
              <el-icon><QuestionFilled /></el-icon>
            </el-button>
          </template>
          <div class="methodology-popover-body">
            <div class="methodology-popover-title">口径与统计说明</div>
            <div v-if="marketData.formula" class="methodology-item"><strong>主口径：</strong>{{ marketData.formula }}</div>
            <div v-if="marketData.csindex?.formula" class="methodology-item"><strong>中证口径：</strong>{{ marketData.csindex.formula }}</div>
            <div v-if="marketData.scope" class="methodology-item"><strong>统计范围：</strong>{{ marketData.scope }}；负净资产保留在合计中。</div>
            <div v-if="marketData.excluded_delisting?.length" class="methodology-item"><strong>剔除退市整理股（{{ marketData.excluded_delisting.length }} 只）：</strong>{{ marketData.excluded_delisting.map((item: any) => `${item.name}（${item.ts_code}）`).join('、') }}</div>
            <div v-if="marketData.limitation" class="methodology-item"><strong>说明：</strong>{{ marketData.limitation }}</div>
          </div>
        </el-popover>
      </div>
      <div class="card-body signal-body" v-if="marketData.pb">
        <div class="stat-item">
          <span class="label" title="大数投资券商导出口径：仅A股、普通股净资产">沪深A股 PB</span>
          <div class="stat-value-row">
            <span class="value fin-primary" :class="signalLevel" :title="marketData.pb?.toFixed(4)">{{ marketData.pb?.toFixed(2) }}</span>
            <span
              v-if="marketData.csindex?.pb != null"
              class="csindex-metric"
              :title="`中证官方口径：${marketData.csindex.pb.toFixed(4)}`"
            >
              <span class="value csindex-num" :class="signalLevel">{{ marketData.csindex.pb.toFixed(2) }}</span>
              <sup class="csindex-badge">中证</sup>
            </span>
          </div>
        </div>
        <div class="stat-item">
          <span class="label">剔除银行后 PB</span>
          <div class="stat-value-row">
            <span class="value" :title="marketData.pb_excluding_bank?.toFixed(4)">{{ marketData.pb_excluding_bank?.toFixed(2) ?? '待补齐' }}</span>
            <span
              v-if="marketData.csindex?.pb_excluding_bank != null"
              class="csindex-metric"
              :title="`中证官方口径：${marketData.csindex.pb_excluding_bank.toFixed(4)}`"
            >
              <span class="value csindex-num">{{ marketData.csindex.pb_excluding_bank.toFixed(2) }}</span>
              <sup class="csindex-badge">中证</sup>
            </span>
          </div>
        </div>
        <div class="stat-item">
          <span class="label">目标仓位</span>
          <div class="stat-value-row">
            <span class="value target">{{ marketData.target_position_pct || '—' }}</span>
            <span
              v-if="marketData.csindex?.target_position_pct"
              class="csindex-metric"
              title="中证官方口径目标仓位"
            >
              <span class="value target csindex-num">{{ marketData.csindex.target_position_pct }}</span>
              <sup class="csindex-badge">中证</sup>
            </span>
          </div>
        </div>
        <div class="stat-item" :title="accountStats.reserveCash > 0 ? `按计仓总资金计算（含场外备用金 ¥${fmtCompact(accountStats.reserveCash)}）` : '当前持仓市值 / 账户总资产'">
          <span class="label">当前仓位</span>
          <span class="value">{{ accountStats.positionRatio?.toFixed(1) || 0 }}%</span>
        </div>
        <div class="stat-item">
          <span class="label">仓位差</span>
          <span class="value" :class="positionDiffClass">{{ positionDiffDisplay }}</span>
        </div>
      </div>
      <div class="card-body signal-body" v-else-if="!marketLoading && marketData.status === 'blocked'">
        <span class="unavailable-hint">整体 PB 所需数据尚未齐全，暂不发布估值和仓位建议。请查看下方原因。</span>
      </div>
      <div class="card-body signal-body" v-else-if="!marketLoading">
        <span class="unavailable-hint">行情数据暂不可用</span>
      </div>
      <div class="card-body signal-body skeleton-row" v-else>
        <div class="skeleton-block" v-for="i in 4" :key="i"></div>
      </div>
      <div v-if="marketData.trade_date" class="aggregate-note">
        <div class="aggregate-meta-bar">
          <span class="aggregate-meta">
            收盘日期 {{ marketData.trade_date }} · 沪深 {{ marketData.all_market?.calculated_count }}/{{ marketData.all_market?.target_count }} 只 · 剔银行 {{ marketData.excluding_bank?.calculated_count }}/{{ marketData.excluding_bank?.target_count }} 只<template v-if="marketData.all_market?.market_value != null && marketData.all_market?.parent_equity != null"> · A股总市值 {{ formatTrillion(marketData.all_market.market_value) }}万亿 · 净资产 {{ formatTrillion(marketData.all_market.parent_equity) }}万亿</template>
          </span>
          <span v-for="(warning, index) in displayWarnings" :key="index" class="aggregate-warning">{{ warning }}</span>
        </div>
      </div>
    </div>

    <!-- ── ZONE 2: 组合健康度 ── -->
    <div class="stat-card accent-green health-card animate-in animate-in-delay-2">
      <div class="card-header">
        <el-icon><PieChart /></el-icon>
        <span>组合健康度</span>
        <el-tag v-if="!holdingsLoading && accountStats.marketValue !== undefined"
          size="small" :type="healthTagType" style="margin-left:auto">
          {{ healthLabel }}
        </el-tag>
      </div>

      <div v-if="holdingsLoading" class="card-body health-body skeleton-row">
        <div class="skeleton-block" v-for="i in 3" :key="i"></div>
      </div>
      <div v-else-if="!currentAccountId" class="empty-hint">
        请先选择账户
      </div>
      <div v-else class="card-body health-body">
        <!-- 持仓数量 -->
        <div class="health-row">
          <span class="health-label">持仓数量</span>
          <span class="health-val" :class="portfolioHealth.isEnough ? 'ok' : 'warn'">
            {{ portfolioHealth.stockCount }} 只
            <span class="health-sub">{{ portfolioHealth.isEnough ? '≥30 ✓' : '< 30 需补充' }}</span>
          </span>
        </div>
        <!-- 行业持仓 -->
        <div class="health-row health-row--industry">
          <span class="health-label">行业持仓</span>
          <div v-if="sortedL1Stats.length === 0" class="health-val" style="color:var(--text-muted)">—</div>
          <div v-else class="industry-groups">
            <div
              v-for="group in industryGroups"
              :key="group.key"
              class="industry-group"
            >
              <span class="industry-group-label">
                <span class="group-dot" :class="group.colorClass"></span>
                {{ group.label }} ({{ group.items.length }})
              </span>
              <div class="industry-grid">
                <router-link
                  v-for="ind in group.items"
                  :key="ind.industry"
                  :to="{ path: '/holdings', query: { l1_industry: ind.industry } }"
                  class="industry-tag-link"
                >
                  <span class="industry-chip" :class="group.colorClass">
                    <span class="chip-name">{{ ind.industry }}</span>
                    <span class="chip-pct">{{ (ind.actual_weight * 100).toFixed(1) }}%</span>
                  </span>
                </router-link>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- ── ZONE 3: 今日操作建议（联动当前账户「操作建议」4步大数巡检） ── -->
    <div class="action-zone animate-in animate-in-delay-3">
      <div class="zone-header-row">
        <div class="zone-header-left">
          <span class="zone-header-title">今日操作建议</span>
          <span v-if="currentAccount?.name" class="zone-acct-pill">{{ currentAccount.name }}</span>
          <span v-if="inspection?.inspected_at" class="zone-meta-time">巡检于 {{ inspection.inspected_at }}</span>
        </div>
        <router-link to="/strategy/signals" class="zone-more-link">
          <span>进入操作建议</span>
          <el-icon><ArrowRight /></el-icon>
        </router-link>
      </div>

      <div v-if="!currentAccountId" class="suggestion-placeholder">请先在顶部选择账户</div>
      <div v-else-if="inspectLoading && !inspection" class="ops-skeleton-grid">
        <div class="skeleton-block" v-for="i in 4" :key="i"></div>
      </div>
      <div v-else-if="inspectError && !inspection" class="ops-error-row">
        <span class="suggestion-placeholder">操作建议巡检暂不可用</span>
        <el-button link size="small" @click="fetchAccountInspection">重试</el-button>
      </div>
      <template v-else-if="inspection">
        <div class="ops-overview-grid">
          <router-link to="/strategy/signals" class="ops-tile ops-tile--sell" :class="{ 'is-active': inspectSellList.length > 0 }">
            <div class="ops-tile-head">
              <span class="ops-tile-label">卖出减半</span>
              <span class="ops-tile-badge" v-if="inspectSellList.length > 0">优先</span>
            </div>
            <div class="ops-tile-val mono" :class="inspectSellList.length > 0 ? 'text-sell' : 'text-muted'">
              {{ inspectSellList.length }} <small>只</small>
            </div>
            <div class="ops-tile-sub" :title="inspectSellPreview">
              {{ inspectSellList.length > 0 ? `回笼 ¥${fmtCompact(inspectSellAmt)} · ${inspectSellPreview}` : '暂无触发减半标的' }}
            </div>
          </router-link>

          <router-link to="/strategy/signals" class="ops-tile ops-tile--buy" :class="{ 'is-active': inspectAddList.length > 0 }">
            <div class="ops-tile-head">
              <span class="ops-tile-label">下跌补仓</span>
            </div>
            <div class="ops-tile-val mono" :class="inspectAddList.length > 0 ? 'text-buy' : 'text-muted'">
              {{ inspectAddList.length }} <small>只</small>
            </div>
            <div class="ops-tile-sub" :title="inspectAddPreview">
              {{ inspectAddList.length > 0 ? `拟补 ¥${fmtCompact(inspectAddAmt)} · ${inspectAddPreview}` : '暂无满足补仓标的' }}
            </div>
          </router-link>

          <router-link to="/strategy/signals" class="ops-tile ops-tile--buy" :class="{ 'is-active': inspectNewBuyList.length > 0 }">
            <div class="ops-tile-head">
              <span class="ops-tile-label">新行业建仓</span>
            </div>
            <div class="ops-tile-val mono" :class="inspectNewBuyList.length > 0 ? 'text-buy' : 'text-muted'">
              {{ inspectNewBuyList.length }} <small>只</small>
            </div>
            <div class="ops-tile-sub" :title="inspectNewBuyPreview">
              {{ inspectNewBuyList.length > 0 ? `拟建 ¥${fmtCompact(inspectNewBuyAmt)} · ${inspectNewBuyPreview}` : '暂无新建仓推荐' }}
            </div>
          </router-link>

          <router-link to="/strategy/signals" class="ops-tile ops-tile--warn" :class="{ 'is-active': inspectOverweightList.length > 0 }">
            <div class="ops-tile-head">
              <span class="ops-tile-label">行业超配 / 冻结</span>
            </div>
            <div class="ops-tile-val mono" :class="inspectOverweightList.length > 0 ? 'text-warn' : 'text-muted'">
              {{ inspectOverweightList.length }} <small>超配</small>
              <span class="ops-tile-sep">/</span>
              {{ inspectFrozenList.length }} <small>冻结</small>
            </div>
            <div class="ops-tile-sub" :title="inspectOverweightPreview">
              {{ inspectOverweightList.length > 0 ? `超配：${inspectOverweightPreview}` : '行业分布均衡' }}
            </div>
          </router-link>
        </div>

        <router-link to="/strategy/signals" class="ops-summary-bar" :class="opsSummaryBarClass">
          <el-icon v-if="opsAllClear"><CircleCheck /></el-icon>
          <span class="ops-summary-text">{{ opsSummaryText }}</span>
          <el-icon class="suggestion-arrow"><ArrowRight /></el-icon>
        </router-link>
      </template>
    </div>

    <!-- ── ZONE 4: 市场历史图表 ── -->
    <div class="chart-section">
      <div class="section-header">
        <h3>市场总市值与估值走势（中证口径）</h3>
        <div class="chart-tools">
          <div class="seg" role="tablist" aria-label="图表指标切换">
            <button type="button" role="tab" class="seg-btn"
              :class="{ 'is-active': marketChartMetric === 'mv' }"
              :aria-selected="marketChartMetric === 'mv'"
              @click="marketChartMetric = 'mv'">总市值</button>
            <button type="button" role="tab" class="seg-btn"
              :class="{ 'is-active': marketChartMetric === 'pb' }"
              :aria-selected="marketChartMetric === 'pb'"
              @click="marketChartMetric = 'pb'">整体 PB</button>
          </div>
          <div class="seg seg--compact" role="tablist" aria-label="时间范围切换">
            <button type="button" role="tab" class="seg-btn"
              :class="{ 'is-active': marketChartRange === '24m' }"
              :aria-selected="marketChartRange === '24m'"
              @click="marketChartRange = '24m'">近24月</button>
            <button type="button" role="tab" class="seg-btn"
              :class="{ 'is-active': marketChartRange === '5y' }"
              :aria-selected="marketChartRange === '5y'"
              @click="marketChartRange = '5y'">近5年</button>
            <button type="button" role="tab" class="seg-btn"
              :class="{ 'is-active': marketChartRange === 'all' }"
              :aria-selected="marketChartRange === 'all'"
              @click="marketChartRange = 'all'">全部</button>
          </div>
          <el-button v-if="marketData.source !== 'market_db_daily_aggregate'" size="small" @click="syncMarketData" :loading="syncing">同步数据</el-button>
        </div>
      </div>
      <div v-if="monthlyData.length > 0" ref="chartRef" class="chart-container chart-container--zoomable"></div>
      <el-empty v-else description="暂无历史走势数据" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, onActivated, onDeactivated, watch, nextTick } from 'vue'
import { holdingsService, getAccountRevision, strategyRevision } from '../services/holdings'
import { strategyService } from '../services/strategy'
import echarts, { type ECharts } from '../utils/echarts'

defineOptions({ name: 'MarketOverview' })
import api from '../api'
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'
import { ElMessage } from 'element-plus'
import { PieChart, CircleCheck, ArrowRight, QuestionFilled } from '@element-plus/icons-vue'
import { getChartColors, buildAxisCommon, buildTooltipTheme, buildLegendTheme } from '../utils/chartTheme'

const store = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(store)

// ── State ──
const marketLoading = ref(false)
const holdingsLoading = ref(false)
const inspectLoading = ref(false)
const inspectError = ref(false)
const syncing = ref(false)

const marketData = ref<any>({})
const accountStats = ref<any>({})
const inspection = ref<any>(null)
const industryStats = ref<any[]>([])
const industryL1Stats = ref<any[]>([])
const monthlyData = ref<any[]>([])
const marketChartMetric = ref<'mv' | 'pb'>('mv')
const marketChartRange = ref<'24m' | '5y' | 'all'>('5y')

const chartRef = ref<HTMLElement>()
let myChart: ECharts | null = null
let themeObserver: MutationObserver | null = null

// ── Signal light logic ──
const signalLevel = computed(() => {
  const pb = marketData.value.pb
  if (marketData.value.signal_usable === false) return 'signal-gray'
  if (!pb) return 'signal-gray'
  if (pb < 2.0) return 'signal-green'
  if (pb < 2.5) return 'signal-yellow'
  return 'signal-red'
})

const signalLabel = computed(() => {
  const pb = marketData.value.pb
  if (marketData.value.signal_usable === false) return '数据待补齐'
  if (!pb) return '数据不可用'
  if (pb < 2.0) return '买入区间'
  if (pb < 2.5) return '观望'
  return '高估区间'
})

const signalTagType = computed(() => {
  const level = signalLevel.value
  if (level === 'signal-green') return 'success'
  if (level === 'signal-yellow') return 'warning'
  if (level === 'signal-red') return 'danger'
  return 'info'
})

// 警告文案附带具体原因标的（最多前 5 只），让用户一眼看到卡在哪几只上
const displayWarnings = computed(() => {
  const d = marketData.value || {}
  const withCodes = (text: string, codes: any) => {
    const list = Array.isArray(codes) ? codes.slice(0, 5) : []
    return list.length ? `${text}（${list.join('、')}）` : text
  }
  return (d.warnings || []).map((warning: string) => {
    if (warning.includes('较旧财报')) return withCodes(warning, d.stale_financial_codes)
    if (warning.includes('银行分类')) return withCodes(warning, d.unknown_industry_codes)
    if (warning.includes('缺失')) return withCodes(warning, d.missing_codes)
    return warning
  })
})

// 中证对照栏的市值/净资产摘要：后端存的是元为单位的字符串，展示为万亿
const formatTrillion = (value: unknown) => {
  const n = Number(value)
  return Number.isFinite(n) ? (n / 1e12).toFixed(2) : '—'
}

// ── Position diff ──
const positionDiff = computed(() => {
  const target = (marketData.value.target_position || 0) * 100
  const actual = accountStats.value.positionRatio || 0
  return actual - target
})

const positionDiffDisplay = computed(() => {
  if (marketData.value.target_position == null) return '—'
  const d = positionDiff.value
  const prefix = d >= 0 ? '+' : ''
  const status = d > 5 ? '超仓' : d < -5 ? '欠仓' : '合理'
  return `${prefix}${d.toFixed(1)}% (${status})`
})

const positionDiffClass = computed(() => {
  if (marketData.value.target_position == null) return ''
  const d = positionDiff.value
  if (d > 5) return 'signal-red'
  if (d < -5) return 'signal-green'
  return ''
})

// ── Portfolio health ──
const portfolioHealth = computed(() => {
  const stockCount = accountStats.value.stockCount || 0
  const isEnough = stockCount >= 30
  // 用一级行业统计做超配检测（颗粒度更合理）
  const overweightIndustries = industryL1Stats.value
    .filter((ind: any) => {
      const actual = ind.actual_weight ?? 0
      const target = ind.target_weight ?? 0
      return actual > target + 0.005  // API 返回小数（0.05=5%），阈值 0.5% = 0.005
    })
    .map((ind: any) => ({
      name: ind.industry,
      excess: ((ind.actual_weight ?? 0) - (ind.target_weight ?? 0)) * 100  // 转为百分比显示
    }))
    .sort((a: any, b: any) => b.excess - a.excess)
  return { stockCount, isEnough, overweightIndustries }
})

const healthLabel = computed(() => {
  const h = portfolioHealth.value
  if (!h.isEnough) return '持仓不足'
  if (h.overweightIndustries.length > 0) return '需关注'
  return '健康'
})

const healthTagType = computed(() => {
  const h = portfolioHealth.value
  if (!h.isEnough) return 'danger'
  if (h.overweightIndustries.length > 0) return 'warning'
  return 'success'
})

// ── Industry L1 display ──
const sortedL1Stats = computed(() =>
  [...industryL1Stats.value].sort((a, b) => (b.actual_weight ?? 0) - (a.actual_weight ?? 0))
)

// 按占比三档分组：超配 >5% / 适中 3–5% / 低配 ≤3%，组内保持 actual_weight 降序
const industryGroups = computed(() => {
  const defs: { key: string; label: string; colorClass: string; test: (w: number) => boolean }[] = [
    { key: 'over', label: '超配 >5%', colorClass: 'ind-red', test: (w) => w > 0.05 },
    { key: 'mid', label: '适中 3–5%', colorClass: 'ind-orange', test: (w) => w > 0.03 && w <= 0.05 },
    { key: 'low', label: '低配 ≤3%', colorClass: 'ind-green', test: (w) => w <= 0.03 },
  ]
  return defs
    .map((d) => ({
      key: d.key,
      label: d.label,
      colorClass: d.colorClass,
      items: sortedL1Stats.value.filter((i: any) => d.test(i.actual_weight ?? 0)),
    }))
    .filter((g) => g.items.length > 0)
})

// ── 今日操作建议（联动「操作建议」大数 4 步账户巡检） ──
const inspectOv = computed(() => inspection.value?.overview || null)
const inspectSellList = computed<any[]>(() => inspection.value?.sell_candidates || [])
const inspectAddList = computed<any[]>(() => inspection.value?.add_candidates || [])
const inspectNewBuyList = computed<any[]>(() => inspection.value?.new_buy_candidates || [])
const inspectOverweightList = computed<any[]>(() => inspection.value?.overweight_industries || [])
const inspectFrozenList = computed<any[]>(() => inspection.value?.frozen_holdings || [])

const inspectSellAmt = computed(() =>
  inspectSellList.value.reduce((s, r) => s + Number(r.estimated_amount ?? r.suggested_amount ?? 0), 0)
)
const inspectAddAmt = computed(() =>
  inspectAddList.value.reduce((s, r) => s + Number(r.estimated_amount ?? r.suggested_amount ?? 0), 0)
)
const inspectNewBuyAmt = computed(() =>
  inspectNewBuyList.value.reduce((s, r) => s + Number(r.estimated_amount ?? r.suggested_amount ?? 0), 0)
)

const joinNames = (list: any[], key = 'name', max = 2) => {
  const names = list.map((r) => r?.[key]).filter(Boolean)
  if (!names.length) return ''
  return names.length > max ? `${names.slice(0, max).join('、')} 等${names.length}项` : names.join('、')
}

const inspectSellPreview = computed(() => joinNames(inspectSellList.value, 'name', 2))
const inspectAddPreview = computed(() => joinNames(inspectAddList.value, 'name', 2))
const inspectNewBuyPreview = computed(() => joinNames(inspectNewBuyList.value, 'name', 2))
const inspectOverweightPreview = computed(() => joinNames(inspectOverweightList.value, 'industry_l1', 2))

const fmtCompact = (n: unknown) => {
  const v = Number(n)
  if (!Number.isFinite(v)) return '0'
  if (Math.abs(v) >= 10000) return `${(v / 10000).toFixed(2)}万`
  return Math.round(v).toLocaleString('zh-CN')
}

const opsAllClear = computed(() => {
  const ov = inspectOv.value
  if (!ov || ov.market_pb_stale || ov.market_halted) return false
  return (
    inspectSellList.value.length === 0 &&
    inspectAddList.value.length === 0 &&
    inspectNewBuyList.value.length === 0 &&
    inspectOverweightList.value.length === 0
  )
})

const opsSummaryBarClass = computed(() => {
  const ov = inspectOv.value
  if (ov?.market_pb_stale || ov?.market_halted) return 'is-warn'
  if (opsAllClear.value) return 'is-good'
  return ''
})

const opsSummaryText = computed(() => {
  const ov = inspectOv.value
  if (!ov) return '点击查看完整操作建议与大数 4 步巡检'
  if (ov.market_pb_stale) {
    return '整体 PB 尚未更新，已暂缓新增买入额度（点击查看卖出减半与冻结守卫明细）'
  }
  if (ov.market_halted) {
    return '大盘整体 PB 触发暂停买入阈值，当前以卖出减半与持有观望为主'
  }
  if (opsAllClear.value) {
    return `当前账户无待执行买卖操作，可新增额度 ¥${fmtCompact(ov.deployable_cash)}，继续持有`
  }
  return `可新增额度 ¥${fmtCompact(ov.deployable_cash)} · 可用现金 ¥${fmtCompact(ov.cash_balance)} · 点击查看明细与 AI 深度诊断`
})

let inspectReqId = 0
const fetchAccountInspection = async () => {
  const accId = currentAccountId.value
  if (!accId) {
    inspection.value = null
    inspectError.value = false
    inspectLoading.value = false
    return
  }
  const reqId = ++inspectReqId
  inspectLoading.value = true
  inspectError.value = false
  inspection.value = null
  try {
    const res = await strategyService.inspectAccount(accId)
    if (reqId !== inspectReqId) return
    if (res.data?.status === 'success') {
      inspection.value = res.data
    } else {
      inspectError.value = true
    }
  } catch (e) {
    if (reqId === inspectReqId) {
      inspectError.value = true
      console.error('Failed to fetch account inspection:', e)
    }
  } finally {
    if (reqId === inspectReqId) inspectLoading.value = false
  }
}

// ── Fetch functions ──
const fetchMarketData = async () => {
  marketLoading.value = true
  marketData.value = {}
  try {
    const res = await api.get('/api/market/current')
    if (res.data.status === 'success') marketData.value = res.data.data
  } catch (e) {
    console.error('Failed to fetch market data:', e)
  } finally {
    marketLoading.value = false
  }
}

let accountReqId = 0
const fetchAccountStats = async () => {
  if (!currentAccountId.value) return
  const reqId = ++accountReqId
  holdingsLoading.value = true
  // 先清空旧状态，避免切换账户时残留上一个账户的健康度/行动建议
  accountStats.value = {}
  industryStats.value = []
  industryL1Stats.value = []
  try {
    const res = await holdingsService.analyzeHoldings(currentAccountId.value)
    if (reqId !== accountReqId) return // 快速切换账户时丢弃过期响应
    if (res.data.status === 'success') {
      const holdings = res.data.holdings || []
      industryStats.value = res.data.industry_stats || []
      industryL1Stats.value = res.data.industry_l1_stats || []
      // 优先采信后端权威口径，缺省时回退前端累加，与持仓分析页保持一致
      const totalMV = res.data.total_market_value ?? holdings.reduce((s: number, h: any) => s + (h.market_value || 0), 0)
      const totalCost = holdings.reduce((s: number, h: any) => s + (h.total_cost || 0), 0)
      const cash = res.data.cash_balance ?? (currentAccount.value?.cash_balance || 0)
      const reserveCash = Math.max(0, Number(res.data.reserve_cash ?? currentAccount.value?.reserve_cash ?? 0))
      const totalAssets = res.data.total_assets ?? (totalMV + cash)
      const effectiveTotalAssets = res.data.effective_total_assets ?? (totalAssets + reserveCash)
      accountStats.value = {
        stockCount: holdings.filter((h: any) => (h.quantity || 0) > 0).length,
        marketValue: totalMV,
        totalCost,
        totalAssets,
        effectiveTotalAssets,
        cash,
        reserveCash,
        positionRatio: effectiveTotalAssets > 0 ? (totalMV / effectiveTotalAssets) * 100 : 0
      }
    }
    // 非 success（warning/error）时保持空状态，不残留旧数据
  } catch (e) {
    if (reqId === accountReqId) console.error('Failed to fetch account stats:', e)
  } finally {
    if (reqId === accountReqId) holdingsLoading.value = false
  }
}

const fetchMonthlyData = async () => {
  try {
    const res = await api.get('/api/market/monthly', { params: { years: 0 } })
    if (res.data.status === 'success') {
      monthlyData.value = Array.isArray(res.data.data) ? res.data.data : []
      nextTick(() => initChart())
    }
  } catch (e) {
    console.error('Failed to fetch monthly data:', e)
  }
}

const syncMarketData = async () => {
  syncing.value = true
  try {
    const res = await api.post('/api/market/sync')
    if (res.data.status === 'success') {
      ElMessage.success(`同步成功: ${res.data.months} 个月`)
      fetchMonthlyData()
    } else {
      ElMessage.error(res.data.message)
    }
  } catch (e) {
    ElMessage.error('同步失败')
  } finally {
    syncing.value = false
  }
}

// ── Market History Chart (with range presets & dataZoom slider) ──
const initChart = () => {
  if (!chartRef.value || monthlyData.value.length === 0) return
  if (myChart) myChart.dispose()
  myChart = echarts.init(chartRef.value as HTMLDivElement)
  const colors = getChartColors()
  const axisCommon = buildAxisCommon()
  const total = monthlyData.value.length
  const months = monthlyData.value.map(d => d.year_month)
  const isPb = marketChartMetric.value === 'pb'

  // 按时间范围预设默认可见窗口，同时保留完整数据以便 dataZoom 任意拖动缩放
  let startIndex = 0
  if (marketChartRange.value === '24m' && total > 24) {
    startIndex = total - 24
  } else if (marketChartRange.value === '5y' && total > 60) {
    startIndex = total - 60
  }

  const pbMarkLines = isPb
    ? [
        { yAxis: 2.0, lineStyle: { color: colors.successColor, type: 'dashed', width: 1 }, label: { formatter: '2.0 买入线', color: colors.successColor, fontSize: 10, position: 'insideEndTop' } },
        { yAxis: 2.5, lineStyle: { color: colors.dangerColor, type: 'dashed', width: 1 }, label: { formatter: '2.5 高估线', color: colors.dangerColor, fontSize: 10, position: 'insideEndTop' } },
      ]
    : []

  const series = isPb
    ? [
        {
          name: '月最高 PB',
          type: 'line',
          data: monthlyData.value.map(d => d.pb_high != null ? Number(Number(d.pb_high).toFixed(2)) : null),
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 2 },
          itemStyle: { color: colors.successColor },
          markLine: pbMarkLines.length ? { symbol: 'none', silent: true, data: pbMarkLines } : undefined,
        },
        {
          name: '月最低 PB',
          type: 'line',
          data: monthlyData.value.map(d => d.pb_low != null ? Number(Number(d.pb_low).toFixed(2)) : null),
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 2 },
          itemStyle: { color: colors.primaryColor },
        },
      ]
    : [
        {
          name: '月最高市值',
          type: 'line',
          data: monthlyData.value.map(d => d.total_mv_high),
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 2 },
          itemStyle: { color: colors.successColor },
        },
        {
          name: '月最低市值',
          type: 'line',
          data: monthlyData.value.map(d => d.total_mv_low),
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 2 },
          itemStyle: { color: colors.primaryColor },
        },
        {
          name: '净资产总额',
          type: 'line',
          data: monthlyData.value.map(d => d.net_assets ?? null),
          smooth: true,
          showSymbol: false,
          lineStyle: { width: 2, type: 'dashed' },
          itemStyle: { color: colors.warningColor },
          areaStyle: { color: colors.warningColor, opacity: 0.07 },
        },
      ]

  myChart.setOption({
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      ...buildTooltipTheme(),
      formatter: (params: any) => {
        const d = monthlyData.value[params[0].dataIndex]
        if (!d) return ''
        const tag = d.caliber === 'csindex_official'
          ? '中证官网'
          : d.caliber === 'csindex_backfill'
            ? '中证口径 · 历史回算'
            : d.caliber === 'daily_aggregate'
              ? '通达信新口径'
              : '历史指数口径'
        const pbH = d.pb_high != null ? Number(d.pb_high).toFixed(2) : '—'
        const pbL = d.pb_low != null ? Number(d.pb_low).toFixed(2) : '—'
        const eq = d.net_assets != null ? `${d.net_assets}万亿` : '—'
        return `<b>${d.year_month}</b> <span style="opacity:0.7;font-size:11px">(${tag})</span><br/>市值高: ${d.total_mv_high}万亿 · PB: ${pbH}<br/>市值低: ${d.total_mv_low}万亿 · PB: ${pbL}<br/>净资产总额: ${eq}`
      }
    },
    legend: { data: isPb ? ['月最高 PB', '月最低 PB'] : ['月最高市值', '月最低市值', '净资产总额'], top: 6, ...buildLegendTheme() },
    grid: { left: 60, right: 30, bottom: 58, top: 44 },
    xAxis: {
      type: 'category',
      data: months,
      ...axisCommon,
      axisLabel: { ...axisCommon.axisLabel, formatter: (val: string) => val.replace('-', '.') },
    },
    yAxis: {
      type: 'value',
      name: isPb ? 'PB' : '市值(万亿)',
      scale: isPb,
      ...axisCommon,
    },
    dataZoom: [
      { type: 'inside', startValue: startIndex, endValue: total - 1 },
      {
        type: 'slider',
        height: 22,
        bottom: 8,
        startValue: startIndex,
        endValue: total - 1,
        borderColor: 'transparent',
        backgroundColor: 'rgba(128, 128, 128, 0.12)',
        fillerColor: 'rgba(10, 132, 255, 0.18)',
        handleStyle: { color: colors.primaryColor, borderColor: colors.primaryColor },
        textStyle: { color: colors.mutedColor, fontSize: 10 },
      },
    ],
    series,
  })
}

// ── Lifecycle ──
const loadAll = async () => {
  await Promise.all([
    fetchMarketData(),
    fetchAccountStats(),
    fetchAccountInspection(),
    fetchMonthlyData(),
  ])
}

const isRouteActive = ref(true)
let accountDirty = false
let lastLoadedRev = -1
let lastStrategyRev = strategyRevision.value

watch(currentAccountId, () => {
  if (!isRouteActive.value) {
    accountDirty = true
    return
  }
  accountDirty = false
  lastLoadedRev = getAccountRevision(currentAccountId.value)
  fetchAccountStats()
  fetchAccountInspection()
})

watch([marketChartMetric, marketChartRange], () => {
  if (monthlyData.value.length > 0) nextTick(() => initChart())
})

const handleResize = () => { myChart?.resize() }

// keep-alive 复用实例：离页期间窗口尺寸可能变化，重新激活后 resize 防止图表变形；切账户/业务变更/策略变更按需刷新
onActivated(() => {
  isRouteActive.value = true
  const curRev = getAccountRevision(currentAccountId.value)
  let needInspect = false
  if (accountDirty || curRev !== lastLoadedRev) {
    accountDirty = false
    lastLoadedRev = curRev
    fetchAccountStats()
    needInspect = true
  }
  if (strategyRevision.value !== lastStrategyRev) {
    lastStrategyRev = strategyRevision.value
    fetchMarketData()
    needInspect = true
  }
  if (needInspect) fetchAccountInspection()
  if (myChart) nextTick(handleResize)
})

onDeactivated(() => {
  isRouteActive.value = false
})

onMounted(() => {
  loadAll()
  window.addEventListener('resize', handleResize)
  themeObserver = new MutationObserver(() => {
    if (monthlyData.value.length > 0) initChart()
  })
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] })
})

onUnmounted(() => {
  themeObserver?.disconnect()
  window.removeEventListener('resize', handleResize)
  myChart?.dispose()
})
</script>

<style scoped>
.aggregate-note { padding: 0 24px 16px; color: var(--text-muted); font-size: 12px; line-height: 1.7; }
.aggregate-meta-bar {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 14px;
  margin-top: 14px;
}
.aggregate-warning { color: var(--el-color-warning); overflow-wrap: anywhere; }
.methodology-details {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px dashed var(--border-color);
}
.methodology-summary {
  cursor: pointer;
  user-select: none;
  color: var(--text-muted);
  font-size: 12px;
  list-style-position: outside;
}
.methodology-summary:hover { color: var(--text-secondary); }
.methodology-item { margin-top: 6px; overflow-wrap: anywhere; }
[data-theme="light"] .methodology-details { border-top-color: rgba(0, 0, 0, 0.08); }
.history-caveat { margin: 0 0 12px; color: var(--text-secondary); font-size: 12px; line-height: 1.6; }
.history-warning { color: var(--warning-color); font-size: 12px; line-height: 1.6; }

/* ── Market history chart segmented controls (aligned with DividendTab) ── */
.chart-tools {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.seg {
  display: inline-flex;
  align-items: center;
  padding: 2px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
  gap: 2px;
}

.seg-btn {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 500;
  padding: 4px 10px;
  border-radius: 6px;
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease;
  font-family: inherit;
  white-space: nowrap;
}

.seg--compact .seg-btn {
  padding: 4px 8px;
}

.seg-btn:hover {
  color: var(--text-secondary);
}

.seg-btn.is-active {
  background: rgba(255, 255, 255, 0.14);
  color: var(--text-color);
  font-weight: 600;
}

[data-theme="light"] .seg {
  background: rgba(15, 23, 42, 0.045);
}

[data-theme="light"] .seg-btn.is-active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.chart-container--zoomable {
  height: 360px !important;
}
.history-period { color: var(--text-secondary); font-size: 12px; margin-right: 8px; }
.history-period select { margin-left: 6px; color: var(--text-color); background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 6px; padding: 5px; }
.market-overview {
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.page-header {
  display: flex;
  align-items: center;
  gap: 12px;
}
/* Neutralize global stacked-layout margins so title & account tag sit on one line */
.page-header .page-title,
.page-header .page-subtitle { margin: 0; }

/* ── Stat Cards ── */
.stat-card {
  background: var(--card-bg);
  border: var(--glass-border);
  backdrop-filter: var(--glass-filter);
  -webkit-backdrop-filter: var(--glass-filter);
  border-radius: var(--radius-lg);
  padding: 22px 24px;
  box-shadow: var(--glass-shadow);
  position: relative;
  overflow: hidden;
  transition: all var(--transition-smooth);
}

.stat-card::before {
  content: '';
  position: absolute;
  top: 0; left: 0; right: 0;
  height: 2px;
  border-radius: 2px 2px 0 0;
}
.stat-card.accent-blue::before  { background: rgba(10, 132, 255, 0.5); }
.stat-card.accent-green::before { background: rgba(48, 209, 88, 0.5); }

.card-header {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 18px;
  color: var(--text-secondary);
  letter-spacing: 0.02em;
}

/* ── Signal Light ── */
.signal-dot-wrap {
  display: inline-flex;
  align-items: center;
}

.signal-dot {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  display: inline-block;
  flex-shrink: 0;
}

.signal-dot.signal-green {
  background: var(--success-color);
  box-shadow: 0 0 0 0 rgba(48, 209, 88, 0.5);
  animation: pulse-green 2s infinite;
}
.signal-dot.signal-yellow {
  background: var(--warning-color);
  box-shadow: 0 0 0 0 rgba(255, 159, 10, 0.5);
  animation: pulse-yellow 2s infinite;
}
.signal-dot.signal-red {
  background: var(--danger-color);
  box-shadow: 0 0 0 0 rgba(255, 69, 58, 0.5);
  animation: pulse-red 2s infinite;
}
.signal-dot.signal-gray {
  background: var(--text-muted);
}

@keyframes pulse-green {
  0%   { box-shadow: 0 0 0 0 rgba(48, 209, 88, 0.5); }
  70%  { box-shadow: 0 0 0 8px rgba(48, 209, 88, 0); }
  100% { box-shadow: 0 0 0 0 rgba(48, 209, 88, 0); }
}
@keyframes pulse-yellow {
  0%   { box-shadow: 0 0 0 0 rgba(255, 159, 10, 0.5); }
  70%  { box-shadow: 0 0 0 8px rgba(255, 159, 10, 0); }
  100% { box-shadow: 0 0 0 0 rgba(255, 159, 10, 0); }
}
@keyframes pulse-red {
  0%   { box-shadow: 0 0 0 0 rgba(255, 69, 58, 0.5); }
  70%  { box-shadow: 0 0 0 8px rgba(255, 69, 58, 0); }
  100% { box-shadow: 0 0 0 0 rgba(255, 69, 58, 0); }
}

/* Signal card body: 5-across grid on desktop */
.signal-body {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 12px 20px;
}

.stat-item {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

/* Hairline dividers between the five headline stats */
.signal-body .stat-item:not(:first-child) {
  border-left: 1px solid var(--border-color);
  padding-left: 20px;
}

/* Hints / skeletons span the full row instead of one grid cell */
.signal-body > .unavailable-hint,
.signal-body > .skeleton-block { grid-column: 1 / -1; }

.stat-item .label {
  font-size: 11px;
  color: var(--text-muted);
  margin-bottom: 4px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  font-weight: 500;
}

.stat-item .value {
  font-size: 23px;
  font-weight: 700;
  color: var(--text-color);
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.stat-item .value.target { color: var(--success-color); }
.signal-green { color: var(--success-color) !important; }
.signal-yellow { color: var(--warning-color) !important; }
.signal-red { color: var(--danger-color) !important; }

.unavailable-hint {
  font-size: 13px;
  color: var(--text-muted);
  padding: 8px 0;
}

.signal-placeholder {
  margin-left: auto;
  font-size: 12px;
  color: var(--text-muted);
}

.signal-refresh { flex-shrink: 0; }

/* ── CSI-index official inline metric with superscript badge (aligned with StockPool .badge-held) ── */
.stat-value-row {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 12px;
}

.csindex-metric {
  display: inline-flex;
  align-items: baseline;
  white-space: nowrap;
}

.csindex-badge {
  position: relative;
  top: -10px;
  margin-left: 3px;
  font-size: 9px;
  line-height: 1.2;
  padding: 1px 4px;
  border-radius: 3px;
  font-weight: 600;
  color: var(--primary-color);
  background: rgba(37, 99, 235, 0.14);
  flex-shrink: 0;
}

.methodology-trigger {
  flex-shrink: 0;
  color: var(--text-muted);
  padding: 2px;
}

.methodology-trigger:hover {
  color: var(--text-color);
}

.methodology-popover-body {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
}

.methodology-popover-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
  margin-bottom: 2px;
}

/* ── Health Card ── */
.health-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.health-row {
  display: flex;
  align-items: center;
  gap: 12px;
}

.health-label {
  font-size: 12px;
  color: var(--text-muted);
  width: 64px;
  flex-shrink: 0;
  letter-spacing: 0.02em;
}

.health-val {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-color);
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.health-val.ok   { color: var(--success-color); }
.health-val.warn { color: var(--warning-color); }

.health-sub {
  font-size: 11px;
  font-weight: 400;
  color: var(--text-muted);
}

.industry-groups {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.health-row--industry {
  align-items: flex-start;
}

.industry-group {
  display: grid;
  grid-template-columns: 108px minmax(0, 1fr);
  align-items: start;
  gap: 10px;
}

.industry-group-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
  line-height: 24px;
  white-space: nowrap;
}

.group-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}

.group-dot.ind-red    { background: var(--danger-color); }
.group-dot.ind-orange { background: var(--warning-color); }
.group-dot.ind-green  { background: var(--success-color); }

.industry-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(128px, 1fr));
  gap: 6px 8px;
}

.industry-tag-link {
  display: block;
  min-width: 0;
  text-decoration: none;
}

.industry-chip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  width: 100%;
  box-sizing: border-box;
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  border: 1px solid currentColor;
  opacity: 0.85;
  transition: opacity 0.15s, transform 0.15s;
  cursor: pointer;
}

.chip-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chip-pct {
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}

.industry-tag-link:hover .industry-chip {
  opacity: 1;
  transform: translateY(-1px);
}

.ind-red    { color: var(--danger-color);  border-color: rgba(255,69,58,0.35);  background: rgba(255,69,58,0.06); }
.ind-orange { color: var(--warning-color); border-color: rgba(255,159,10,0.35); background: rgba(255,159,10,0.06); }
.ind-green  { color: var(--success-color); border-color: rgba(48,209,88,0.35);  background: rgba(48,209,88,0.06); }

.empty-hint {
  font-size: 13px;
  color: var(--text-muted);
  padding: 8px 0;
}

/* ── Action Zone (今日操作建议) ── */
.action-zone {
  background: var(--card-bg);
  border: var(--glass-border);
  backdrop-filter: var(--glass-filter);
  -webkit-backdrop-filter: var(--glass-filter);
  border-radius: var(--radius-lg);
  padding: 20px 24px;
  box-shadow: var(--glass-shadow);
}

.zone-header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}

.zone-header-left {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.zone-header-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
  letter-spacing: 0.02em;
}

.zone-acct-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--primary-glow);
  color: var(--primary-color);
}

.zone-meta-time {
  font-size: 11.5px;
  color: var(--text-muted);
}

.zone-more-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--primary-color);
  text-decoration: none;
  transition: opacity 0.15s ease;
}

.zone-more-link:hover {
  opacity: 0.8;
}

.ops-skeleton-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.ops-error-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.ops-overview-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}

.ops-tile {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px 14px;
  border-radius: var(--radius-md);
  background: rgba(255, 255, 255, 0.035);
  border: 1px solid var(--border-color);
  text-decoration: none;
  color: var(--text-color);
  transition: transform 0.16s ease, border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease;
  min-width: 0;
}

[data-theme="light"] .ops-tile {
  background: rgba(15, 23, 42, 0.02);
}

.ops-tile:hover {
  transform: translateY(-1px);
  border-color: rgba(10, 132, 255, 0.35);
  background: rgba(10, 132, 255, 0.06);
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.08);
}

.ops-tile--sell.is-active { border-left: 3px solid var(--danger-color); }
.ops-tile--buy.is-active { border-left: 3px solid var(--primary-color); }
.ops-tile--warn.is-active { border-left: 3px solid var(--warning-color); }

.ops-tile-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.ops-tile-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.ops-tile-badge {
  font-size: 10px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(220, 38, 38, 0.12);
  color: var(--danger-color);
}

.ops-tile-val {
  font-size: 20px;
  font-weight: 700;
  line-height: 1.2;
  letter-spacing: -0.02em;
}

.ops-tile-val small {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--text-muted);
}

.ops-tile-sep {
  margin: 0 4px;
  color: var(--text-muted);
  font-weight: 400;
}

.ops-tile-sub {
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

.text-sell { color: var(--danger-color); }
.text-buy { color: var(--primary-color); }
.text-warn { color: var(--warning-color); }
.text-muted { color: var(--text-muted); }

.ops-summary-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  border-radius: var(--radius-md);
  background: rgba(255, 255, 255, 0.035);
  border: 1px solid var(--border-color);
  text-decoration: none;
  font-size: 12.5px;
  color: var(--text-secondary);
  transition: all 0.16s ease;
}

.ops-summary-bar:hover {
  border-color: rgba(10, 132, 255, 0.35);
  background: rgba(10, 132, 255, 0.06);
  color: var(--text-color);
}

.ops-summary-bar.is-good {
  background: rgba(48, 209, 88, 0.07);
  border-color: rgba(48, 209, 88, 0.24);
  color: var(--success-color);
  font-weight: 500;
}

.ops-summary-bar.is-warn {
  background: rgba(255, 159, 10, 0.08);
  border-color: rgba(255, 159, 10, 0.28);
  color: var(--warning-color);
}

.ops-summary-text {
  flex: 1;
  min-width: 0;
}

.suggestion-arrow { color: var(--text-muted); font-size: 14px; flex-shrink: 0; }

.suggestion-placeholder {
  font-size: 13px;
  color: var(--text-muted);
  padding: 8px 0;
}

/* ── Skeleton ── */
.skeleton-row {
  display: flex;
  gap: 12px;
}

.skeleton-block {
  flex: 1;
  height: 48px;
  border-radius: var(--radius-sm);
  background: linear-gradient(90deg,
    rgba(255,255,255,0.04) 25%,
    rgba(255,255,255,0.08) 50%,
    rgba(255,255,255,0.04) 75%
  );
  background-size: 200% 100%;
  animation: shimmer 1.4s infinite;
}

@keyframes shimmer {
  0%   { background-position: 200% 0; }
  100% { background-position: -200% 0; }
}

/* ── Chart Sections ── */
.chart-section {
  background: var(--card-bg);
  border: var(--glass-border);
  backdrop-filter: var(--glass-filter);
  -webkit-backdrop-filter: var(--glass-filter);
  border-radius: var(--radius-lg);
  padding: 24px;
  box-shadow: var(--glass-shadow);
  animation: fadeInUp 0.4s ease-out both;
  animation-delay: 0.3s;
}

.section-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 20px;
}

.section-header h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-color);
}

.chart-container {
  width: 100%;
  height: 420px;
}

/* ── Responsive ── */
@media (max-width: 1400px) {
  .chart-container {
    height: 320px;
  }
}
@media (max-width: 1100px) {
  .signal-body { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .signal-body .stat-item:not(:first-child) { border-left: none; padding-left: 0; }
  .ops-overview-grid, .ops-skeleton-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 960px) {
  .compare-summary { flex-basis: 100%; margin-left: 0; }
}
@media (max-width: 700px) {
  .stat-card { padding: 18px 16px; }
  .signal-body { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .aggregate-note { padding: 0 0 4px; overflow-wrap: anywhere; }
  .section-header { gap: 12px; flex-wrap: wrap; }
  .chart-container { height: 280px; }
  .signal-compare-row { gap: 4px 12px; padding: 8px 10px; }
  .compare-item { white-space: normal; overflow-wrap: anywhere; }
  .industry-group { grid-template-columns: minmax(0, 1fr); gap: 6px; }
  .industry-grid { grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); }
}
</style>
