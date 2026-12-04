<template>
  <div class="pf-page">
    <!-- ── 顶部控制沙盘 ── -->
    <div class="pf-panel pf-controls">
      <div class="pf-ctrl-top">
        <div class="pf-ctrl-group">
          <label class="pf-label">规划总资金 (¥)</label>
          <div class="pf-cap-row">
            <el-input-number
              v-model="capital"
              :min="10000"
              :step="100000"
              :precision="0"
              size="small"
              style="width: 170px"
            />
            <div v-if="accountOptions" class="pf-cap-presets">
              <button type="button" class="pf-chip-btn" @click="applyCapital(accountOptions.total_assets)">
                总资产 ¥{{ Math.round(accountOptions.total_assets).toLocaleString() }}
              </button>
              <button type="button" class="pf-chip-btn" @click="applyCapital(accountOptions.net_invested)">
                净投入 ¥{{ Math.round(accountOptions.net_invested).toLocaleString() }}
              </button>
              <button type="button" class="pf-chip-btn" @click="applyCapital(accountOptions.cash_balance)">
                可用现金 ¥{{ Math.round(accountOptions.cash_balance).toLocaleString() }}
              </button>
            </div>
          </div>
        </div>

        <div class="pf-ctrl-group">
          <label class="pf-label">单行业上限 (%)</label>
          <el-input-number
            v-model="indCapPct"
            :min="0.5"
            :max="25"
            :step="0.5"
            :precision="1"
            size="small"
            style="width: 115px"
          />
        </div>

        <div class="pf-ctrl-group">
          <label class="pf-label">行业代表排序</label>
          <div class="ui-seg ui-seg--sm">
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': rankBy === 'score' }" @click="rankBy = 'score'">三好综合分</button>
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': rankBy === 'win_prob' }" @click="rankBy = 'win_prob'">绝对胜算</button>
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': rankBy === 'pb_rel' }" @click="rankBy = 'pb_rel'">最低 PB/锚</button>
          </div>
        </div>

        <div class="pf-ctrl-actions">
          <el-button size="small" plain :disabled="rows.length === 0" @click="exportCsv">
            导出 CSV
          </el-button>
          <el-button type="primary" size="small" :loading="loading" @click="generatePlan">
            生成组合方案
          </el-button>
        </div>
      </div>

      <div class="pf-ctrl-bottom">
        <el-checkbox v-model="excludeLoss" size="small">剔除亏损股 (PE≤0)</el-checkbox>
        <el-checkbox v-model="excludeHighRisk" size="small">剔除高风险排雷股</el-checkbox>
        <el-checkbox v-model="compareAccount" size="small" :disabled="!currentAccountId">
          对比当前账户持仓（{{ currentAccount?.name || '未选账户' }}）
        </el-checkbox>
        <el-checkbox v-model="scaleToCap" size="small">
          超限时自动等比缩放（上限 {{ (effectiveCapHint * 100).toFixed(1) }}%）
        </el-checkbox>

        <span class="pf-market-badge" v-if="defaultsInfo?.market_pb != null">
          大盘 PB <strong class="mono">{{ Number(defaultsInfo.market_pb).toFixed(2) }}</strong>
          <template v-if="defaultsInfo.target_position_ratio != null">
            · 动态目标仓位 <strong class="mono">{{ (defaultsInfo.target_position_ratio * 100).toFixed(1) }}%</strong>
          </template>
        </span>
      </div>
    </div>

    <!-- ── 4 列 KPI 概览卡 ── -->
    <div v-if="summary" class="pf-grid-4">
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">建议总投入 / 仓位比</span>
          <span :class="['dcs-pill', liveCompliant ? 'pill-ok' : 'pill-danger']">
            {{ liveCompliant ? '合规' : '超限' }}{{ summary.was_scaled ? ' · 已缩放' : '' }}
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          ¥{{ liveTotalInvested.toLocaleString() }}
          <small>{{ (liveInvestRatio * 100).toFixed(1) }}%</small>
        </div>
        <p class="dcs-kpi-foot mono">
          整手实买约 ¥{{ Math.round(liveTotalActualAmt).toLocaleString() }} · 策略上限 {{ (summary.max_total_ratio * 100).toFixed(1) }}%
        </p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">留存现金缓冲</span>
          <span class="dcs-pill pill-info">防御垫</span>
        </div>
        <div class="dcs-kpi-primary mono text-ok">
          ¥{{ Math.round(Math.max(capital - liveTotalInvested, 0)).toLocaleString() }}
          <small>{{ (Math.max(1 - liveInvestRatio, 0) * 100).toFixed(1) }}%</small>
        </div>
        <p class="dcs-kpi-foot">
          数据日期 {{ summary.data_date || '—' }} · 数据源 {{ sourceLabel(summary.data_source) }}
        </p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">覆盖行业 &amp; 质量</span>
          <span :class="['dcs-pill', rows.length >= summary.min_industries_target ? 'pill-ok' : 'pill-warn']">
            底线 {{ summary.min_industries_target }} 行业
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ rows.length }} <small>个行业</small>
        </div>
        <p class="dcs-kpi-foot mono">
          平均胜算 {{ (liveAvgWinProb * 100).toFixed(1) }}% · 均分 {{ liveAvgScore.toFixed(1) }}
        </p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">账户持仓对比</span>
          <span class="dcs-pill pill-neutral">
            {{ summary.account_comparison.enabled ? summary.account_comparison.account_name : '新建沙盘' }}
          </span>
        </div>
        <div class="dcs-kpi-primary mono" v-if="summary.account_comparison.enabled">
          {{ summary.account_comparison.underweight_count }} <small>欠配 / 新建</small>
        </div>
        <div class="dcs-kpi-primary mono" v-else>
          — <small>未开启对比</small>
        </div>
        <p class="dcs-kpi-foot" v-if="summary.account_comparison.enabled">
          已达标 {{ summary.account_comparison.balanced_count }} · 超配 {{ summary.account_comparison.overweight_count }} · 现仓位 {{ (summary.account_comparison.current_position_ratio * 100).toFixed(1) }}%
        </p>
        <p class="dcs-kpi-foot" v-else>
          已剔除 ST {{ summary.filtered_stats.st_or_delist }} · 亏损 {{ summary.filtered_stats.loss }} · 高风险 {{ summary.filtered_stats.high_risk }}
        </p>
      </article>
    </div>

    <!-- ── 行业配置可视化柱图（可折叠） ── -->
    <div v-if="rows.length > 0" class="pf-panel">
      <div class="pf-section-head">
        <div>
          <span class="pf-section-title">行业目标配置分布（Top 20 行业）</span>
          <span class="pf-section-sub" v-if="summary?.account_comparison?.enabled">蓝柱：目标建议金额 · 橙柱：当前账户持仓市值</span>
        </div>
        <el-button size="small" link @click="showChart = !showChart">
          {{ showChart ? '收起图表' : '展开图表' }}
        </el-button>
      </div>
      <div v-show="showChart" ref="chartRef" class="pf-chart" />
    </div>

    <!-- ── 组合明细表 ── -->
    <div v-if="rows.length > 0" class="pf-panel">
      <div class="pf-table-toolbar">
        <div class="pf-tb-left">
          <el-input v-model="keyword" size="small" placeholder="搜索行业 / 代码 / 名称…" clearable style="width: 200px" />
          <div v-if="summary?.account_comparison?.enabled" class="ui-seg ui-seg--sm">
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': statusFilter === '' }" @click="statusFilter = ''">全部 ({{ rows.length }})</button>
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': statusFilter === 'new' }" @click="statusFilter = 'new'">待新建</button>
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': statusFilter === 'underweight' }" @click="statusFilter = 'underweight'">欠配</button>
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': statusFilter === 'balanced' }" @click="statusFilter = 'balanced'">达标</button>
            <button type="button" class="ui-seg-btn" :class="{ 'is-active': statusFilter === 'overweight' }" @click="statusFilter = 'overweight'">超配</button>
          </div>
        </div>
        <span class="pf-tb-tip">点击行业右侧「换股」可切换该行业 Top 3 备选并实时重算</span>
      </div>

      <el-table :data="filteredRows" v-loading="loading" style="width: 100%" max-height="560">
        <el-table-column prop="industry" label="行业" width="112" fixed="left">
          <template #default="{ row }">
            <span class="ind-name">{{ row.industry }}</span>
          </template>
        </el-table-column>

        <el-table-column label="推荐标的（可换备选）" min-width="205" fixed="left">
          <template #default="{ row }">
            <div class="stock-pick-cell">
              <button type="button" class="stock-link-btn" @click="openDrawer(row)">
                <span class="stock-name">{{ row.name }}</span>
                <span class="stock-code mono">{{ row.ts_code }}</span>
              </button>
              <el-dropdown
                v-if="row.alternatives && row.alternatives.length > 1"
                trigger="click"
                @command="(code: string) => swapAlternative(row, code)"
              >
                <button type="button" class="swap-btn" title="切换同行业 Top 3 备选">换股 ▾</button>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item
                      v-for="(alt, idx) in row.alternatives"
                      :key="alt.ts_code"
                      :command="alt.ts_code"
                      :disabled="alt.ts_code === row.ts_code"
                    >
                      <span class="mono">#{{ idx + 1 }}</span> {{ alt.name }} ({{ alt.ts_code }}) · 分{{ alt.score }} · PB {{ alt.pb.toFixed(2) }}
                    </el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="三好分" width="76" align="right">
          <template #header>
            <button type="button" class="th-sort-btn" @click="sortState.toggleSort('score')">
              评分 {{ sortState.sortIcon('score') }}
            </button>
          </template>
          <template #default="{ row }">
            <el-tooltip
              :content="`PB分: ${row.pb_score ?? '—'} · PE分: ${row.pe_score ?? '—'} · 1Y低点分: ${row.dist_score ?? '—'}`"
              placement="top"
            >
              <span class="mono score-val">{{ row.score.toFixed(1) }}</span>
            </el-tooltip>
          </template>
        </el-table-column>

        <el-table-column label="PB / 锚" width="110" align="right">
          <template #header>
            <button type="button" class="th-sort-btn" @click="sortState.toggleSort('pb_rel')">
              PB/锚 {{ sortState.sortIcon('pb_rel') }}
            </button>
          </template>
          <template #default="{ row }">
            <span class="mono">{{ row.pb.toFixed(2) }}</span>
            <span class="muted mono"> / {{ row.anchor_pb }}</span>
            <el-tag :type="getRelType(row.pb_rel)" size="small" style="margin-left: 4px">{{ row.pb_rel }}</el-tag>
          </template>
        </el-table-column>

        <el-table-column label="PE" width="68" align="right">
          <template #default="{ row }">
            <el-tag v-if="row.pe_is_loss" type="danger" size="small">亏损</el-tag>
            <span v-else class="mono">{{ row.pe_ttm != null ? row.pe_ttm.toFixed(1) : '—' }}</span>
          </template>
        </el-table-column>

        <el-table-column label="绝对胜算" width="142">
          <template #header>
            <button type="button" class="th-sort-btn" @click="sortState.toggleSort('win_prob')">
              绝对胜算 {{ sortState.sortIcon('win_prob') }}
            </button>
          </template>
          <template #default="{ row }">
            <el-tooltip
              :content="`PB胜算 ${Math.round(row.win_prob_pb * 100)}%${row.win_prob_pe != null ? ` · PE胜算 ${Math.round(row.win_prob_pe * 100)}%` : ''}`"
              placement="top"
            >
              <div class="win-prob-cell">
                <span class="mono prob-val">{{ Math.round(row.win_prob * 100) }}%</span>
                <el-progress
                  :percentage="Math.round(row.win_prob * 100)"
                  :color="getProbColor(row.win_prob)"
                  :show-text="false"
                  :stroke-width="6"
                  style="flex: 1"
                />
              </div>
            </el-tooltip>
          </template>
        </el-table-column>

        <el-table-column label="配置比" width="76" align="right">
          <template #header>
            <button type="button" class="th-sort-btn" @click="sortState.toggleSort('alloc_ratio')">
              配置比 {{ sortState.sortIcon('alloc_ratio') }}
            </button>
          </template>
          <template #default="{ row }">
            <span class="mono">{{ (row.alloc_ratio * 100).toFixed(1) }}%</span>
          </template>
        </el-table-column>

        <el-table-column label="现价 / 整手" width="120" align="right">
          <template #default="{ row }">
            <span class="mono">{{ row.close_price != null ? `¥${row.close_price.toFixed(2)}` : '—' }}</span>
            <span class="muted mono" v-if="row.suggested_shares > 0"> · {{ row.suggested_shares }}股</span>
          </template>
        </el-table-column>

        <el-table-column label="建议金额" width="106" align="right">
          <template #header>
            <button type="button" class="th-sort-btn" @click="sortState.toggleSort('suggested_amt')">
              建议金额 {{ sortState.sortIcon('suggested_amt') }}
            </button>
          </template>
          <template #default="{ row }">
            <span class="mono">¥{{ Number(row.suggested_amt).toLocaleString() }}</span>
          </template>
        </el-table-column>

        <el-table-column v-if="summary?.account_comparison?.enabled" label="当前持仓 / 缺口" width="160" align="right">
          <template #header>
            <button type="button" class="th-sort-btn" @click="sortState.toggleSort('gap_amt')">
              持仓/缺口 {{ sortState.sortIcon('gap_amt') }}
            </button>
          </template>
          <template #default="{ row }">
            <div class="gap-cell">
              <span class="mono muted">现 ¥{{ Math.round(row.current_mv).toLocaleString() }}</span>
              <el-tag :type="rebalanceTagType(row.rebalance_status)" size="small" effect="plain">
                {{ rebalanceLabel(row.rebalance_status, row.gap_amt) }}
              </el-tag>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="122" align="right" fixed="right">
          <template #default="{ row }">
            <div class="row-actions">
              <el-button size="small" link type="primary" @click="addToWatchlist(row)">+自选</el-button>
              <el-button size="small" type="danger" plain :disabled="quickBuyDisabled" @click="openBuyDialog(row)">买入</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 空态 -->
    <div v-else-if="!loading" class="pf-panel">
      <EmptyState
        title="设定资金与筛选口径，构建大数目标组合"
        desc="直连全市场正式估值与排雷数据库，自动按行业分层抽样并对比当前账户持仓缺口"
        action-label="立即生成方案"
        @action="generatePlan"
      />
    </div>

    <StockWorkspaceDrawer
      v-model:visible="drawerVisible"
      context="stock_pool"
      :stock="drawerStock"
      :stock-list="drawerStockList"
      @select-stock="(s: any) => { drawerStock = s }"
      @trade-success="onTradeSuccess"
    />

    <TradeDialog
      v-model:visible="tradeVisible"
      type="BUY"
      :stock="tradeStock"
      :prefill-form="tradePrefill"
      @success="onTradeSuccess"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onUnmounted, onActivated, onDeactivated } from 'vue'
import { storeToRefs } from 'pinia'
import { ElMessage } from 'element-plus'
import echarts, { type ECharts } from '../utils/echarts'
import { getChartColors, buildAxisCommon, buildTooltipTheme, buildLegendTheme } from '../utils/chartTheme'
import { useAccountStore } from '../stores/account'
import { notifyHoldingsChanged, getAccountRevision } from '../services/holdings'
import { portfolioService, type PortfolioRow, type PortfolioSummary } from '../services/portfolio'
import { watchlistService } from '../services/watchlist'
import { useTriStateSort, compareNullableNumber } from '../composables/useTriStateSort'
import { getShanghaiDateString } from '../utils/date'
import { userMessage } from '../api'
import EmptyState from '../components/EmptyState.vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'
import TradeDialog from '../components/TradeDialog.vue'

defineOptions({ name: 'Portfolio' })

const accountStore = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(accountStore)

const capital = ref(1_000_000)
const indCapPct = ref(3.0)
const rankBy = ref<'score' | 'win_prob' | 'pb_rel'>('score')
const excludeLoss = ref(true)
const excludeHighRisk = ref(true)
const compareAccount = ref(true)
const scaleToCap = ref(false)

const loading = ref(false)
const defaultsLoading = ref(false)
const defaultsInfo = ref<any>(null)
const rows = ref<PortfolioRow[]>([])
const summary = ref<PortfolioSummary | null>(null)
const planAccountId = ref('')
const planRevision = ref(-1)
const planComparedAccount = ref(false)
const showChart = ref(true)
const keyword = ref('')
const statusFilter = ref('')

const isRouteActive = ref(true)
let accountDirty = false
let accountChainEpoch = 0
let defaultsReqId = 0
let planReqId = 0
let lastLoadedAccountId = ''
let lastLoadedRev = -1
let mountChainRunning = false
let mountChainEpoch = -1
let mountChainAccId = ''
let hasGeneratedPlan = false
let autoGeneratePending = true

const quickBuyDisabled = computed(() => {
  if (loading.value || defaultsLoading.value) return true
  const curAcc = currentAccountId.value || ''
  if (!curAcc) return false
  return planAccountId.value !== curAcc || planRevision.value !== getAccountRevision(curAcc)
})

const sortState = useTriStateSort<'score' | 'pb_rel' | 'win_prob' | 'alloc_ratio' | 'suggested_amt' | 'gap_amt'>('alloc_ratio', 'desc')

const chartRef = ref<HTMLDivElement | null>(null)
let chartInst: ECharts | null = null
let themeObserver: MutationObserver | null = null

// Drawer & TradeDialog
const drawerVisible = ref(false)
const drawerStock = ref<any>(null)
const tradeVisible = ref(false)
const tradeStock = ref<any>(null)
const tradePrefill = ref<{ price: number; amount: number; date: string; remarks: string } | undefined>(undefined)

const accountOptions = computed(() => defaultsInfo.value?.account || null)
const effectiveCapHint = computed(() => {
  const maxR = defaultsInfo.value?.max_total_ratio ?? 0.667
  const pbR = defaultsInfo.value?.target_position_ratio
  if (typeof pbR === 'number' && pbR >= 0) return Math.min(maxR, pbR)
  return maxR
})

// Live computed aggregates (react immediately when user swaps an industry alternative!)
const liveTotalInvested = computed(() => rows.value.reduce((s, r) => s + Number(r.suggested_amt || 0), 0))
const liveTotalActualAmt = computed(() => rows.value.reduce((s, r) => s + Number(r.actual_amt || 0), 0))
const liveInvestRatio = computed(() => (capital.value > 0 ? liveTotalInvested.value / capital.value : 0))
const liveCompliant = computed(() => liveInvestRatio.value <= (summary.value?.max_total_ratio ?? 0.667) + 1e-4)
const liveAvgWinProb = computed(() =>
  rows.value.length ? rows.value.reduce((s, r) => s + r.win_prob, 0) / rows.value.length : 0
)
const liveAvgScore = computed(() =>
  rows.value.length ? rows.value.reduce((s, r) => s + r.score, 0) / rows.value.length : 0
)

const filteredRows = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  const list = rows.value.filter((r) => {
    if (statusFilter.value && r.rebalance_status !== statusFilter.value) return false
    if (!kw) return true
    return (
      r.industry.toLowerCase().includes(kw) ||
      r.ts_code.toLowerCase().includes(kw) ||
      r.name.toLowerCase().includes(kw)
    )
  })
  const key = sortState.sortKey.value
  const order = sortState.sortOrder.value
  if (!key || !order) return list
  return [...list].sort((a, b) => compareNullableNumber(a[key], b[key], order))
})

const drawerStockList = computed(() =>
  filteredRows.value.map(r => ({
    ts_code: r.ts_code,
    name: r.name,
    industry: r.industry,
    pb: r.pb,
    pe: r.pe_ttm,
    pe_is_loss: r.pe_is_loss,
    anchor_pb: r.anchor_pb,
    score: r.score,
    price: r.close_price,
  }))
)

const applyCapital = (val: number) => {
  if (val && val > 0) capital.value = Math.round(val)
}

const sourceLabel = (src: string) => {
  if (src === 'market_db') return '正式估值库'
  if (src === 'stock_pool') return '优选池'
  if (src === 'market_enriched_csv') return '快照 CSV'
  return src || '—'
}

const getRelType = (val: number) => {
  if (val <= 0.7) return 'success'
  if (val <= 1.0) return 'primary'
  if (val >= 1.5) return 'danger'
  return 'warning'
}

const getProbColor = (prob: number) => {
  if (prob >= 0.9) return 'var(--success-color)'
  if (prob >= 0.8) return 'var(--primary-color)'
  return '#f59e0b'
}

const rebalanceTagType = (s: string) => {
  if (s === 'overweight') return 'danger'
  if (s === 'balanced') return 'success'
  if (s === 'underweight') return 'warning'
  return 'info'
}

const rebalanceLabel = (s: string, gap: number) => {
  if (s === 'new') return `新建 +¥${Math.round(gap).toLocaleString()}`
  if (s === 'underweight') return `欠配 +¥${Math.round(gap).toLocaleString()}`
  if (s === 'overweight') return `超配 ¥${Math.round(gap).toLocaleString()}`
  return '已达标'
}

const fetchDefaultsInternal = async (
  syncCap = false,
  expectedEpoch = accountChainEpoch,
  expectedAccountId = currentAccountId.value || '',
): Promise<boolean> => {
  const reqId = ++defaultsReqId
  defaultsLoading.value = true
  try {
    const res = await portfolioService.getDefaults(expectedAccountId || null)
    if (
      reqId !== defaultsReqId ||
      expectedEpoch !== accountChainEpoch ||
      expectedAccountId !== (currentAccountId.value || '')
    ) {
      return false
    }
    if (res.data.status === 'success') {
      defaultsInfo.value = res.data.data
      if (defaultsInfo.value.industry_cap) {
        indCapPct.value = Number((defaultsInfo.value.industry_cap * 100).toFixed(1))
      }
      if (syncCap && defaultsInfo.value.account?.total_assets > 0) {
        capital.value = Math.round(defaultsInfo.value.account.total_assets)
      }
      return true
    }
    return false
  } catch {
    return false
  } finally {
    if (reqId === defaultsReqId) defaultsLoading.value = false
  }
}

const generatePlanInternal = async (
  expectedEpoch = accountChainEpoch,
  expectedAccountId = currentAccountId.value || '',
) => {
  hasGeneratedPlan = true
  autoGeneratePending = false
  const reqId = ++planReqId
  const reqCompare = compareAccount.value
  const reqRev = getAccountRevision(expectedAccountId)
  loading.value = true
  try {
    const res = await portfolioService.generate({
      capital: capital.value,
      industry_cap: Number((indCapPct.value / 100).toFixed(4)),
      group_by: 'tdx_l1',
      rank_by: rankBy.value,
      exclude_loss: excludeLoss.value,
      exclude_high_risk: excludeHighRisk.value,
      top_n_per_industry: 3,
      scale_to_cap: scaleToCap.value,
      account_id: reqCompare && expectedAccountId ? expectedAccountId : null,
    })
    if (
      reqId !== planReqId ||
      expectedEpoch !== accountChainEpoch ||
      expectedAccountId !== (currentAccountId.value || '') ||
      reqRev !== getAccountRevision(expectedAccountId)
    ) {
      return
    }
    if (res.data.status === 'success') {
      rows.value = res.data.data || []
      summary.value = res.data.summary || null
      planAccountId.value = expectedAccountId
      planRevision.value = reqRev
      planComparedAccount.value = Boolean(res.data.summary?.account_comparison?.enabled ?? reqCompare)
      lastLoadedAccountId = expectedAccountId
      lastLoadedRev = reqRev
      ElMessage.success(`已构建 ${rows.value.length} 个行业组合方案`)
      await nextTick()
      if (
        reqId === planReqId &&
        expectedEpoch === accountChainEpoch &&
        expectedAccountId === (currentAccountId.value || '') &&
        reqRev === getAccountRevision(expectedAccountId)
      ) {
        renderChart()
      }
    } else {
      ElMessage.warning(res.data.message || '无符合条件标的')
      rows.value = []
      summary.value = null
      planAccountId.value = ''
      planRevision.value = -1
      planComparedAccount.value = false
    }
  } catch (e: any) {
    if (
      reqId !== planReqId ||
      expectedEpoch !== accountChainEpoch ||
      expectedAccountId !== (currentAccountId.value || '') ||
      reqRev !== getAccountRevision(expectedAccountId)
    ) {
      return
    }
    ElMessage.error('构建失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    if (reqId === planReqId) {
      loading.value = false
    }
  }
}

const generatePlan = () => generatePlanInternal(accountChainEpoch, currentAccountId.value || '')

const swapAlternative = (row: PortfolioRow, targetCode: string) => {
  const alt = row.alternatives?.find(a => a.ts_code === targetCode)
  if (!alt) return
  Object.assign(row, {
    ...alt,
    gap_amt: Number((alt.suggested_amt - row.current_mv).toFixed(2)),
  })
  nextTick().then(() => renderChart())
  ElMessage.success(`行业「${row.industry}」代表已切换为 ${alt.name}`)
}

const renderChart = () => {
  if (!chartRef.value || !showChart.value || rows.value.length === 0) return
  if (!chartInst) chartInst = echarts.init(chartRef.value)

  const colors = getChartColors()
  const axisCommon = buildAxisCommon()
  const top20 = [...rows.value].sort((a, b) => b.suggested_amt - a.suggested_amt).slice(0, 20)
  const labels = top20.map(r => r.industry)
  const targetVals = top20.map(r => Math.round(r.suggested_amt))
  const curVals = top20.map(r => Math.round(r.current_mv || 0))
  const hasCompare = Boolean(summary.value?.account_comparison?.enabled)

  const series: any[] = [
    {
      name: '目标建议 (¥)',
      type: 'bar',
      data: targetVals,
      barMaxWidth: 18,
      itemStyle: { color: colors.primaryColor, borderRadius: [4, 4, 0, 0] },
    },
  ]
  if (hasCompare) {
    series.push({
      name: '当前持仓 (¥)',
      type: 'bar',
      data: curVals,
      barMaxWidth: 18,
      itemStyle: { color: '#f59e0b', borderRadius: [4, 4, 0, 0] },
    })
  }

  chartInst.setOption({
    backgroundColor: 'transparent',
    textStyle: { color: colors.textColor },
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' }, ...buildTooltipTheme() },
    legend: { right: 12, top: 2, ...buildLegendTheme() },
    grid: { left: 60, right: 20, top: 34, bottom: 56 },
    xAxis: {
      type: 'category',
      data: labels,
      ...axisCommon,
      axisLabel: { ...axisCommon.axisLabel, rotate: 30, fontSize: 11 },
    },
    yAxis: {
      type: 'value',
      ...axisCommon,
      axisLabel: {
        ...axisCommon.axisLabel,
        formatter: (v: number) => (v >= 10000 ? `${(v / 10000).toFixed(1)}万` : String(v)),
      },
    },
    series,
  }, true)
}

const openDrawer = (row: PortfolioRow) => {
  drawerStock.value = {
    ts_code: row.ts_code,
    name: row.name,
    industry: row.industry,
    pb: row.pb,
    pe: row.pe_ttm,
    pe_is_loss: row.pe_is_loss,
    anchor_pb: row.anchor_pb,
    score: row.score,
    price: row.close_price,
  }
  drawerVisible.value = true
}

const addToWatchlist = async (row: PortfolioRow) => {
  try {
    const res = await watchlistService.addItem(row.ts_code, row.name, `大数组合(${row.industry}) 胜算${Math.round(row.win_prob * 100)}%`)
    if (res.data.status === 'success') {
      ElMessage.success(`已将 ${row.name} 加入自选股`)
    } else {
      ElMessage.info(res.data.message || '已在自选股中')
    }
  } catch (e: any) {
    ElMessage.error('加入自选失败: ' + userMessage(e, ''))
  }
}

const openBuyDialog = (row: PortfolioRow) => {
  if (!currentAccountId.value) {
    ElMessage.warning('请先在顶栏选择一个账户')
    return
  }
  if (quickBuyDisabled.value) {
    ElMessage.warning('当前账户组合方案正在更新，请稍后再发起买入')
    return
  }
  tradeStock.value = { ts_code: row.ts_code, name: row.name, price: row.close_price || 0 }
  tradePrefill.value = {
    price: Number((row.close_price || 0).toFixed(2)),
    amount: row.suggested_shares > 0 ? row.suggested_shares : 100,
    date: getShanghaiDateString(),
    remarks: `大数组合建仓(${row.industry})`,
  }
  tradeVisible.value = true
}

const onTradeSuccess = async (payload?: string | { account_id?: string }) => {
  const curAcc = currentAccountId.value || ''
  const payloadAcc = typeof payload === 'string' ? payload : payload?.account_id
  const affected = payloadAcc || curAcc
  if (affected) notifyHoldingsChanged(affected)
  if (affected && affected !== curAcc) return
  // 作废成交前在途生成请求，并在读取默认参数前按账户/revision 立即使旧方案失效
  planReqId++
  loading.value = false
  const curRev = getAccountRevision(curAcc)
  const hadStalePlan =
    rows.value.length > 0 ||
    hasGeneratedPlan ||
    Boolean(planAccountId.value)
  const shouldRecompute =
    hadStalePlan && (compareAccount.value || planComparedAccount.value || planRevision.value !== curRev)
  if (!curAcc || planAccountId.value !== curAcc || planRevision.value !== curRev) {
    planAccountId.value = ''
    planRevision.value = -1
    planComparedAccount.value = false
  }
  const epoch = accountChainEpoch
  const ok = await fetchDefaultsInternal(false, epoch, curAcc)
  if (epoch !== accountChainEpoch || curAcc !== (currentAccountId.value || '')) return
  if (!ok) {
    if (shouldRecompute) {
      ElMessage.error('成交后默认参数读取失败，请点击「生成大数组合」重新计算')
    }
    return
  }
  if (shouldRecompute) {
    await generatePlanInternal(epoch, curAcc)
  }
}

const exportCsv = () => {
  if (!rows.value.length) return
  const headers = ['行业', '代码', '名称', '三好评分', 'PB', '锚点PB', 'PB比', 'PE', '绝对胜算%', '配置比%', '现价', '建议股数', '建议金额', '当前持仓', '目标差额']
  const lines = rows.value.map(r => [
    r.industry, r.ts_code, r.name, r.score, r.pb, r.anchor_pb, r.pb_rel,
    r.pe_is_loss ? '亏损' : (r.pe_ttm ?? ''),
    (r.win_prob * 100).toFixed(1),
    (r.alloc_ratio * 100).toFixed(1),
    r.close_price ?? '',
    r.suggested_shares,
    r.suggested_amt,
    Math.round(r.current_mv || 0),
    Math.round(r.gap_amt || 0),
  ].join(','))
  const csv = '\uFEFF' + [headers.join(','), ...lines].join('\n')
  const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `dashu_portfolio_${getShanghaiDateString()}.csv`
  a.click()
  URL.revokeObjectURL(url)
}

const onResize = () => chartInst?.resize()

watch(showChart, (v) => {
  if (v) nextTick().then(() => { renderChart(); chartInst?.resize() })
})

const runAccountChain = async (syncCap: boolean, onlyIfNeeded = true) => {
  const epoch = accountChainEpoch
  const targetAcc = currentAccountId.value || ''
  const curRev = getAccountRevision(targetAcc)
  const revisionStale =
    Boolean(targetAcc) &&
    Boolean(planAccountId.value) &&
    (planAccountId.value !== targetAcc || planRevision.value !== curRev)
  if (revisionStale) {
    planAccountId.value = ''
    planRevision.value = -1
    planComparedAccount.value = false
  }
  const ok = await fetchDefaultsInternal(syncCap, epoch, targetAcc)
  if (epoch !== accountChainEpoch || targetAcc !== (currentAccountId.value || '')) return
  if (!ok) {
    if (onlyIfNeeded && (rows.value.length > 0 || hasGeneratedPlan || revisionStale)) {
      ElMessage.error('账户默认参数读取失败，请点击「生成大数组合」重新计算')
    }
    return
  }
  if (!onlyIfNeeded || rows.value.length === 0 || compareAccount.value || revisionStale) {
    await generatePlanInternal(epoch, targetAcc)
  }
}

watch(currentAccountId, async () => {
  const epoch = ++accountChainEpoch
  defaultsReqId++
  planReqId++
  loading.value = false
  defaultsLoading.value = false
  const shouldGenerate = rows.value.length > 0 || hasGeneratedPlan || autoGeneratePending
  rows.value = []
  summary.value = null
  planAccountId.value = ''
  planRevision.value = -1
  planComparedAccount.value = false
  tradeVisible.value = false
  drawerVisible.value = false
  drawerStock.value = null
  if (!isRouteActive.value) {
    accountDirty = true
    return
  }
  accountDirty = false
  const targetAcc = currentAccountId.value || ''
  const ok = await fetchDefaultsInternal(true, epoch, targetAcc)
  if (ok && epoch === accountChainEpoch && targetAcc === (currentAccountId.value || '') && shouldGenerate) {
    await generatePlanInternal(epoch, targetAcc)
  }
}, { flush: 'sync' })

onMounted(async () => {
  window.addEventListener('resize', onResize)
  themeObserver = new MutationObserver(() => renderChart())
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] })
  mountChainRunning = true
  mountChainEpoch = accountChainEpoch
  mountChainAccId = currentAccountId.value || ''
  try {
    await runAccountChain(true, false)
  } finally {
    mountChainRunning = false
  }
})

onActivated(() => {
  isRouteActive.value = true
  const curAcc = currentAccountId.value || ''
  const curRev = getAccountRevision(curAcc)
  const mountStillMatches = mountChainRunning && mountChainEpoch === accountChainEpoch && mountChainAccId === curAcc
  if (!mountStillMatches && (accountDirty || curAcc !== lastLoadedAccountId || curRev !== lastLoadedRev)) {
    const needSyncCap = accountDirty || curAcc !== lastLoadedAccountId
    accountDirty = false
    void runAccountChain(needSyncCap, true)
  }
  nextTick().then(() => chartInst?.resize())
})

onDeactivated(() => {
  isRouteActive.value = false
})

onUnmounted(() => {
  window.removeEventListener('resize', onResize)
  themeObserver?.disconnect()
  chartInst?.dispose()
})
</script>

<style scoped>
.pf-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding-bottom: 20px;
}

.pf-panel {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  overflow: hidden;
}

.pf-controls {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.pf-ctrl-top {
  display: flex;
  align-items: flex-end;
  gap: 18px;
  flex-wrap: wrap;
}

.pf-ctrl-group {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.pf-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}

.pf-cap-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.pf-cap-presets {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.pf-chip-btn {
  border: 1px solid var(--border-color);
  background: rgba(128, 128, 128, 0.06);
  color: var(--text-secondary);
  font-size: 11px;
  padding: 3px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
}
.pf-chip-btn:hover {
  border-color: var(--primary-color);
  color: var(--primary-color);
}

.pf-ctrl-actions {
  margin-left: auto;
  display: flex;
  gap: 8px;
}

.pf-ctrl-bottom {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  padding-top: 10px;
  border-top: 1px solid var(--border-color);
}

.pf-market-badge {
  margin-left: auto;
  font-size: 12px;
  color: var(--text-secondary);
}

.pf-grid-4 {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.dcs-kpi-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  padding: 13px 15px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.dcs-kpi-head { display: flex; justify-content: space-between; align-items: center; }
.dcs-kpi-label { font-size: 12px; font-weight: 600; color: var(--text-secondary); }
.dcs-pill { font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 999px; }
.pill-ok { background: rgba(48, 209, 88, 0.14); color: var(--success-color); }
.pill-danger { background: rgba(255, 69, 58, 0.14); color: var(--danger-color); }
.pill-warn { background: rgba(245, 158, 11, 0.15); color: #f59e0b; }
.pill-info { background: rgba(10, 132, 255, 0.14); color: var(--primary-color); }
.pill-neutral { background: rgba(128, 128, 128, 0.14); color: var(--text-secondary); }
.dcs-kpi-primary { font-size: 20px; font-weight: 700; color: var(--text-color); line-height: 1.2; }
.dcs-kpi-primary small { font-size: 12px; font-weight: 500; color: var(--text-secondary); margin-left: 4px; }
.text-ok { color: var(--success-color); }
.dcs-kpi-foot { margin: 0; font-size: 11.5px; color: var(--text-secondary); }

.pf-section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-color);
}
.pf-section-title { font-size: 13px; font-weight: 600; color: var(--text-color); }
.pf-section-sub { font-size: 11.5px; color: var(--text-muted); margin-left: 10px; }
.pf-chart { height: 240px; padding: 8px 8px 0; }

.pf-table-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-color);
}
.pf-tb-left { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.pf-tb-tip { font-size: 11.5px; color: var(--text-muted); }

.ind-name { font-size: 12.5px; font-weight: 600; color: var(--text-color); }

.stock-pick-cell {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}
.stock-link-btn {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  border: none;
  background: transparent;
  padding: 0;
  cursor: pointer;
}
.stock-name { font-size: 13px; font-weight: 600; color: var(--text-color); }
.stock-link-btn:hover .stock-name { color: var(--primary-color); text-decoration: underline; }
.stock-code { font-size: 11px; color: var(--primary-color); }

.swap-btn {
  border: 1px solid var(--border-color);
  background: rgba(128, 128, 128, 0.08);
  color: var(--text-secondary);
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 5px;
  cursor: pointer;
  flex-shrink: 0;
}
.swap-btn:hover { border-color: var(--primary-color); color: var(--primary-color); }

.win-prob-cell { display: flex; align-items: center; gap: 8px; }
.prob-val { font-size: 12px; width: 34px; text-align: right; color: var(--text-secondary); }
.score-val { color: var(--primary-color); font-weight: 700; }

.gap-cell {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
}

.row-actions { display: flex; align-items: center; justify-content: flex-end; gap: 4px; }

.th-sort-btn {
  border: none;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
  padding: 0;
}
.th-sort-btn:hover { color: var(--primary-color); }

.mono {
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.muted { color: var(--text-secondary); font-size: 11.5px; }

@media (max-width: 1100px) {
  .pf-grid-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
