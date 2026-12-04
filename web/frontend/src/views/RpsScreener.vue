<template>
  <div class="rps-page">
    <!-- ══ 顶部 5 种陶博士典型用法策略卡片 ══ -->
    <div class="strategy-grid">
      <button
        v-for="s in strategies"
        :key="s.key"
        type="button"
        class="strategy-card"
        :class="{ 'is-active': activeStrategy === s.key }"
        @click="selectStrategy(s.key)"
      >
        <div class="sc-head">
          <span class="sc-name">{{ s.name }}</span>
          <span class="sc-count">{{ counts[s.key] ?? 0 }}</span>
        </div>
        <div class="sc-sub">{{ s.subtitle }}</div>
      </button>
    </div>

    <!-- ══ 当前策略公式说明 + 筛选工具栏 ══ -->
    <div class="rps-toolbar-card">
      <div v-if="activeMeta" class="formula-banner">
        <span class="formula-tag">策略口径</span>
        <span class="formula-text">{{ activeMeta.formula }}</span>
      </div>

      <div class="toolbar-row">
        <div class="toolbar-left">
          <el-input
            v-model="keyword"
            placeholder="搜索代码 / 名称 / 行业…"
            clearable
            size="small"
            style="width: 210px;"
          />
          <el-select
            v-model="industryFilter"
            placeholder="全部一级行业"
            clearable
            filterable
            size="small"
            style="width: 150px;"
          >
            <el-option v-for="ind in industryOptions" :key="ind" :label="ind" :value="ind" />
          </el-select>

          <div class="m-switcher" title="红线高亮阈值 M（同时作为「三线共振」与「红线领涨股」的筛选门槛）">
            <span class="m-label">红线 M</span>
            <button
              v-for="m in [85, 87, 90]"
              :key="m"
              type="button"
              class="m-btn"
              :class="{ 'is-active': threshold === m }"
              @click="changeThreshold(m)"
            >{{ m }}</button>
          </div>

          <el-checkbox v-model="onlyNotHeld" size="small">仅看未持仓</el-checkbox>
        </div>

        <div class="toolbar-right">
          <span class="meta-info">
            命中 <b>{{ filteredRows.length }}</b> 只
            <template v-if="tradeDate"> · 数据日期 {{ tradeDate }}</template>
          </span>
          <el-button size="small" :loading="refreshing" @click="handleRefresh">
            刷新 RPS
          </el-button>
        </div>
      </div>
    </div>

    <!-- ══ 结果表格 ══ -->
    <div class="rps-table-card" v-loading="loading" @wheel="handleTableWheel">
      <el-table
        v-if="filteredRows.length > 0"
        ref="rpsTableRef"
        :data="filteredRows"
        size="small"
        stripe
        class="rps-table"
        :default-sort="{ prop: activeStrategy === 'blue_diamond' ? 'rps_50' : 'rps_sum', order: 'descending' }"
        @sort-change="handleRpsSortChange"
        @header-dragend="syncTableScroll"
        @row-click="openDetail"
      >
        <el-table-column label="股票" width="148" fixed="left">
          <template #default="{ row }">
            <div class="cell-stock">
              <div class="stock-name-row">
                <span class="stock-name">{{ row.name }}</span>
                <span v-if="row.is_held" class="badge-held">已持</span>
              </div>
              <span class="stock-code">{{ row.ts_code }}</span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="行业" min-width="115" prop="industry_l1" sortable>
          <template #default="{ row }">
            <div class="cell-ind" @click.stop="toggleIndustry(row.industry_l1)">
              <span class="ind-l1" :class="{ 'is-active': industryFilter === row.industry_l1 }">{{ row.industry_l1 || '—' }}</span>
              <span v-if="row.industry" class="ind-l2">{{ row.industry }}</span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="现价 / 距1年高" min-width="115" align="right" prop="pct_to_1y_high" sortable>
          <template #default="{ row }">
            <div class="cell-num">
              <span class="num-main">¥{{ Number(row.latest).toFixed(2) }}</span>
              <span class="num-sub" :class="row.pct_to_1y_high >= 95 ? 'chg-up' : 'text-muted'">
                高点 {{ Number(row.pct_to_1y_high).toFixed(1) }}%
              </span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="RPS50" min-width="82" align="right" prop="rps_50" sortable>
          <template #default="{ row }">
            <span class="rps-val" :class="rpsClass(row.rps_50)">{{ fmtRps(row.rps_50) }}</span>
          </template>
        </el-table-column>

        <el-table-column label="RPS120" min-width="86" align="right" prop="rps_120" sortable>
          <template #default="{ row }">
            <span class="rps-val" :class="rpsClass(row.rps_120)">{{ fmtRps(row.rps_120) }}</span>
          </template>
        </el-table-column>

        <el-table-column label="RPS250" min-width="86" align="right" prop="rps_250" sortable>
          <template #default="{ row }">
            <span class="rps-val" :class="rpsClass(row.rps_250)">{{ fmtRps(row.rps_250) }}</span>
          </template>
        </el-table-column>

        <el-table-column label="120+250" min-width="90" align="right" prop="rps_sum" sortable>
          <template #default="{ row }">
            <span class="mono-val" :class="(row.rps_sum ?? 0) > 185 ? 'chg-up fw-bold' : ''">
              {{ row.rps_sum != null ? row.rps_sum.toFixed(1) : '—' }}
            </span>
          </template>
        </el-table-column>

        <el-table-column label="RPS10 / 20" min-width="108" align="right" prop="rps_20" sortable>
          <template #default="{ row }">
            <div class="cell-num">
              <span class="mono-sm" :class="(row.rps_10 ?? 0) >= threshold ? 'chg-up' : ''">10: {{ fmtRps(row.rps_10) }}</span>
              <span class="mono-sm" :class="(row.rps_20 ?? 0) >= threshold ? 'chg-up' : 'text-muted'">20: {{ fmtRps(row.rps_20) }}</span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="PB / PE" min-width="96" align="right" prop="pb" sortable>
          <template #default="{ row }">
            <div class="cell-num">
              <span class="mono-val">{{ row.pb != null ? row.pb.toFixed(2) : '—' }}</span>
              <span class="num-sub text-muted">PE {{ row.pe_ttm != null ? row.pe_ttm.toFixed(1) : '—' }}</span>
            </div>
          </template>
        </el-table-column>

        <el-table-column
          label="ROE"
          min-width="76"
          align="right"
          prop="roe_ttm"
          sortable="custom"
        >
          <template #header>
            <span title="ROE_TTM（%）= PB / PE_TTM × 100（≥12% 优 / <8% 偏低）">ROE</span>
          </template>
          <template #default="{ row }">
            <span
              v-if="row.roe_ttm != null"
              class="mono-val"
              :style="{
                color: row.roe_ttm >= 12 ? '#16a34a' : row.roe_ttm < 8 ? '#94a3b8' : '',
                fontWeight: row.roe_ttm >= 12 ? 600 : 400,
              }"
              :title="`ROE_TTM = ${Number(row.roe_ttm).toFixed(1)}%`"
            >{{ Number(row.roe_ttm).toFixed(1) }}%</span>
            <span v-else class="text-muted">—</span>
          </template>
        </el-table-column>

        <el-table-column label="命中标签" min-width="155">
          <template #default="{ row }">
            <div class="tag-list">
              <span v-for="t in row.matched_tags" :key="t" class="match-tag">{{ t }}</span>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="自选" width="64" align="center" fixed="right">
          <template #default="{ row }">
            <button
              type="button"
              class="star-btn"
              :class="{ 'is-starred': row.in_watchlist }"
              :title="row.in_watchlist ? '已在自选股中' : '加入自选股跟踪'"
              @click.stop="toggleWatchlist(row)"
            >
              <el-icon><Star /></el-icon>
            </button>
          </template>
        </el-table-column>
      </el-table>

      <el-empty v-else-if="!loading" description="当前策略与筛选条件下暂无命中股票" />

      <!-- 吸底水平滚动条 -->
      <div v-show="filteredRows.length > 0 && hasHorizontalOverflow" class="sticky-x-scrollbar" role="region" aria-label="RPS选股水平滚动条">
        <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft <= 1" aria-label="向左滑动" @click="scrollTableHorizontally(-320)">‹</button>
        <div ref="stickyScrollbarRef" class="sticky-x-track" @scroll="onStickyScroll">
          <div class="sticky-x-spacer" :style="{ width: spacerWidth + 'px' }"></div>
        </div>
        <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft >= tableMaxScrollLeft - 1" aria-label="向右滑动" @click="scrollTableHorizontally(320)">›</button>
      </div>
    </div>

    <!-- 右侧全高个股投研工作台（K线 · RPS · PB 三图联动 + 决策买量 + ↑/↓切股） -->
    <StockWorkspaceDrawer
      v-model:visible="drawerVisible"
      context="stock_pool"
      :stock="activeStock"
      :stock-list="filteredRows"
      :account-name="currentAccount?.name || ''"
      :total-assets="accountTotalAssets"
      :cash-balance="accountCashBalance"
      :holdings="accountHoldings"
      :max-industry-pct="strategyMaxIndustryPct"
      :max-stock-pct="strategyMaxStockPct"
      @select-stock="(row) => { activeStock = row }"
      @trade-success="handleDrawerTradeSuccess"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onActivated, onDeactivated } from 'vue'
import { useStickyTableHorizontalScroll } from '../composables/useStickyTableHorizontalScroll'
import { holdingsService, notifyHoldingsChanged, getAccountRevision } from '../services/holdings'
import { storeToRefs } from 'pinia'
import { ElMessage } from 'element-plus'
import { Star } from '@element-plus/icons-vue'
import { useAccountStore } from '../stores/account'
import { watchlistService } from '../services/watchlist'
import { strategyService } from '../services/strategy'
import {
  rpsScreenerService,
  type RpsScreenerItem,
  type RpsStrategyKey,
  type RpsStrategyMeta,
} from '../services/rpsScreener'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'
import type { HoldingBrief } from '../utils/watchlistBuyPlan'

defineOptions({ name: 'RpsScreener' })

const accountStore = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(accountStore)

const loading = ref(false)
const refreshing = ref(false)
const activeStrategy = ref<RpsStrategyKey>('daily_watch_v3')
const threshold = ref<number>(90)
const tradeDate = ref<string | null>(null)
const strategies = ref<RpsStrategyMeta[]>([
  { key: 'daily_watch_v3', name: '每日观察选股 3.0', subtitle: '2024-12-01 · 新高/低回撤 + 阶梯高 RPS', formula: '' },
  { key: 'train_track', name: '顺向火车轨', subtitle: '2024-04-14 · 双线强度 + 多头排列主升', formula: '' },
  { key: 'blue_diamond', name: '蓝色钻石·强势回踩', subtitle: '2024-06-13 · 极强股短线回踩低吸', formula: '' },
  { key: 'resonance', name: '三线共振', subtitle: '短中长全周期同步站上红线 M', formula: '' },
  { key: 'redline', name: '红线领涨股', subtitle: '全市场前 10% 欧奈尔强势股池', formula: '' },
])
const counts = ref<Record<string, number>>({})
const rows = ref<RpsScreenerItem[]>([])

const keyword = ref('')
const industryFilter = ref('')
const onlyNotHeld = ref(false)

const activeMeta = computed(() => strategies.value.find((s) => s.key === activeStrategy.value) || null)

const industryOptions = computed(() => {
  const set = new Set<string>()
  for (const r of rows.value) {
    if (r.industry_l1) set.add(r.industry_l1)
  }
  return Array.from(set).sort()
})

const rpsTableRef = ref<any>(null)
const stickyScrollbarRef = ref<HTMLElement | null>(null)
const {
  hasHorizontalOverflow,
  spacerWidth,
  scrollLeft: tableScrollLeft,
  maxScrollLeft: tableMaxScrollLeft,
  onStickyScroll,
  scrollByDelta: scrollTableHorizontally,
  handleTableWheel,
  syncMetrics: syncTableScroll,
} = useStickyTableHorizontalScroll(rpsTableRef, stickyScrollbarRef)

const roeSortOrder = ref<'ascending' | 'descending' | null>(null)
function handleRpsSortChange({ prop, order }: { prop?: string; order?: 'ascending' | 'descending' | null }) {
  roeSortOrder.value = prop === 'roe_ttm' && order ? order : null
}

const filteredRows = computed(() => {
  let list = rows.value
  if (onlyNotHeld.value) {
    list = list.filter((r) => !r.is_held)
  }
  if (industryFilter.value) {
    list = list.filter((r) => r.industry_l1 === industryFilter.value)
  }
  const kw = keyword.value.trim().toLowerCase()
  if (kw) {
    list = list.filter(
      (r) =>
        r.ts_code.toLowerCase().includes(kw) ||
        r.name.toLowerCase().includes(kw) ||
        (r.industry_l1 || '').toLowerCase().includes(kw) ||
        (r.industry || '').toLowerCase().includes(kw)
    )
  }
  if (roeSortOrder.value) {
    const dir = roeSortOrder.value === 'ascending' ? 1 : -1
    return [...list].sort((a, b) => {
      const aNull = a.roe_ttm == null
      const bNull = b.roe_ttm == null
      if (aNull && bNull) return 0
      if (aNull) return 1
      if (bNull) return -1
      return (a.roe_ttm! - b.roe_ttm!) * dir
    })
  }
  return list
})

function fmtRps(v: number | null): string {
  return v != null && Number.isFinite(v) ? v.toFixed(1) : '—'
}

function rpsClass(v: number | null): string {
  if (v == null) return 'text-muted'
  if (v >= threshold.value) return 'rps-strong'
  if (v >= 80) return 'rps-mid'
  return 'text-muted'
}

function toggleIndustry(ind: string) {
  if (!ind) return
  industryFilter.value = industryFilter.value === ind ? '' : ind
}

let screenerReqId = 0
let screenerReqKey = ''
const screenerStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
let lastScreenerAccountId = ''
let lastScreenerHoldingsRev = -1

const buildScreenerKey = (accId: string, strategy: RpsStrategyKey, thr: number, hRev: number) =>
  `${accId}::${strategy}::${thr}::${hRev}`

async function fetchScreener() {
  const reqId = ++screenerReqId
  const reqStrategy = activeStrategy.value
  const reqThreshold = threshold.value
  const reqAccId = currentAccountId.value || ''
  const reqHRev = getAccountRevision(reqAccId)
  screenerReqKey = buildScreenerKey(reqAccId, reqStrategy, reqThreshold, reqHRev)
  loading.value = true
  screenerStatus.value = 'loading'
  try {
    const res = await rpsScreenerService.screen({
      strategy: reqStrategy,
      threshold: reqThreshold,
      account_id: reqAccId || undefined,
    })
    if (
      reqId !== screenerReqId ||
      reqStrategy !== activeStrategy.value ||
      reqThreshold !== threshold.value ||
      reqAccId !== (currentAccountId.value || '')
    ) {
      return
    }
    if (getAccountRevision(reqAccId) !== reqHRev) {
      if (isRouteActive.value) {
        await fetchScreener()
      } else {
        screenerStatus.value = 'idle'
      }
      return
    }
    if (res.data?.strategies) strategies.value = res.data.strategies
    counts.value = res.data?.counts || {}
    tradeDate.value = res.data?.trade_date || null
    rows.value = Array.isArray(res.data?.data) ? res.data.data : []
    lastScreenerAccountId = reqAccId
    lastScreenerHoldingsRev = reqHRev
    screenerStatus.value = 'ready'
  } catch (e: any) {
    if (reqId !== screenerReqId) return
    screenerStatus.value = 'error'
    ElMessage.error(e?.response?.data?.detail || '加载 RPS 强度选股失败')
  } finally {
    if (reqId === screenerReqId) loading.value = false
  }
}

function selectStrategy(key: RpsStrategyKey) {
  if (activeStrategy.value === key) return
  activeStrategy.value = key
  industryFilter.value = ''
  rows.value = []
  fetchScreener()
}

function changeThreshold(m: number) {
  if (threshold.value === m) return
  threshold.value = m
  rows.value = []
  fetchScreener()
}

async function handleRefresh() {
  refreshing.value = true
  try {
    const res = await rpsScreenerService.refresh()
    ElMessage.success(res.data?.message || 'RPS 刷新完成')
    await fetchScreener()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '刷新 RPS 失败')
  } finally {
    refreshing.value = false
  }
}

async function toggleWatchlist(row: RpsScreenerItem) {
  if (row.in_watchlist) {
    ElMessage.info(`${row.name} 已在自选股列表中`)
    return
  }
  try {
    await watchlistService.addItem(row.ts_code, row.name, `RPS强度选股:${activeMeta.value?.name || activeStrategy.value}`)
    row.in_watchlist = true
    ElMessage.success(`已添加 ${row.name} 到自选股`)
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '加入自选失败')
  }
}

// ── 投研抽屉 & 账户持仓上下文 ──
const drawerVisible = ref(false)
const activeStock = ref<any | null>(null)
const accountHoldings = ref<HoldingBrief[]>([])
const accountTotalAssets = ref(0)
const accountCashBalance = ref(0)
const strategyMaxIndustryPct = ref(3.0)
const strategyMaxStockPct = ref<number | undefined>(undefined)

function openDetail(row: RpsScreenerItem) {
  activeStock.value = row
  drawerVisible.value = true
}

let holdingsReqId = 0
let holdingsReqAccId = ''
let holdingsReqRev = -1
const holdingsStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
let lastHoldingsAccountId = ''
let lastHoldingsRev = -1

async function loadAccountHoldings(force = false) {
  const accId = currentAccountId.value || ''
  const reqId = ++holdingsReqId
  const reqRev = getAccountRevision(accId)
  if (!accId) {
    holdingsReqAccId = ''
    holdingsReqRev = reqRev
    accountHoldings.value = []
    accountTotalAssets.value = 0
    accountCashBalance.value = 0
    holdingsStatus.value = 'ready'
    lastHoldingsAccountId = ''
    lastHoldingsRev = reqRev
    return
  }
  holdingsReqAccId = accId
  holdingsReqRev = reqRev
  holdingsStatus.value = 'loading'
  try {
    const res = await holdingsService.analyzeHoldings(accId, { force })
    if (reqId !== holdingsReqId || accId !== (currentAccountId.value || '')) return
    if (getAccountRevision(accId) !== reqRev) {
      if (isRouteActive.value) {
        await loadAccountHoldings(true)
      } else {
        holdingsStatus.value = 'idle'
      }
      return
    }
    if (res.data?.status === 'success') {
      const reserveCash = Math.max(0, Number(res.data.reserve_cash ?? currentAccount.value?.reserve_cash ?? 0))
      const cashBalance = Number(res.data.cash_balance ?? currentAccount.value?.cash_balance ?? 0)
      const totalAssets = Number(res.data.effective_total_assets ?? ((res.data.total_assets ?? 0) + reserveCash))
      accountTotalAssets.value = totalAssets
      accountCashBalance.value = cashBalance + reserveCash
      const list = Array.isArray(res.data.holdings) ? res.data.holdings : []
      accountHoldings.value = list
        .filter((h: any) => Number(h.quantity || 0) > 0)
        .map((h: any) => {
          const mv = Number(h.market_value || 0)
          return {
            ts_code: h.ts_code,
            name: h.name,
            quantity: Number(h.quantity || 0),
            market_value: mv,
            actual_weight: h.actual_weight != null ? Number(h.actual_weight) : (totalAssets > 0 ? mv / totalAssets : 0),
            cost: h.cost != null ? Number(h.cost) : undefined,
            total_cost: h.total_cost != null ? Number(h.total_cost) : undefined,
            profit: h.profit != null ? Number(h.profit) : undefined,
            profit_pct: h.profit_pct != null ? Number(h.profit_pct) : undefined,
            industry_l1: h.industry_l1 || h.tdx_l1 || undefined,
            industry: h.industry || undefined,
          }
        })
      holdingsStatus.value = 'ready'
      lastHoldingsAccountId = accId
      lastHoldingsRev = reqRev
    } else if (res.data?.status === 'warning') {
      accountHoldings.value = []
      holdingsStatus.value = 'ready'
      lastHoldingsAccountId = accId
      lastHoldingsRev = reqRev
    } else {
      holdingsStatus.value = 'error'
    }
  } catch {
    if (reqId !== holdingsReqId || accId !== (currentAccountId.value || '')) return
    holdingsStatus.value = 'error'
  }
}

async function loadStrategyLimits() {
  try {
    const res = await strategyService.getConfig('dashu_v1')
    const pl = res.data?.data?.config?.buy_rules?.position_limits
    if (pl?.max_industry_pct != null) strategyMaxIndustryPct.value = Number(pl.max_industry_pct)
    if (pl?.max_stock_pct != null) strategyMaxStockPct.value = Number(pl.max_stock_pct)
  } catch {
    // 静默
  }
}

const isRouteActive = ref(true)
let accountDirty = false

function handleDrawerTradeSuccess(affectedAccountId?: unknown) {
  const cur = currentAccountId.value
  const affected = (typeof affectedAccountId === 'string' && affectedAccountId) || cur
  notifyHoldingsChanged(affected)
  if (affected === cur) {
    loadAccountHoldings(true)
    fetchScreener()
  }
}

watch(currentAccountId, () => {
  screenerReqId++
  holdingsReqId++
  loading.value = false
  screenerStatus.value = 'idle'
  holdingsStatus.value = 'idle'
  rows.value = []
  drawerVisible.value = false
  activeStock.value = null
  accountHoldings.value = []
  accountTotalAssets.value = 0
  accountCashBalance.value = 0
  if (!isRouteActive.value) {
    accountDirty = true
    return
  }
  accountDirty = false
  fetchScreener()
  loadAccountHoldings()
})

onActivated(() => {
  isRouteActive.value = true
  const accId = currentAccountId.value || ''
  const curRev = getAccountRevision(accId)
  const wantKey = buildScreenerKey(accId, activeStrategy.value, threshold.value, curRev)
  const screenerInFlight = screenerStatus.value === 'loading' && screenerReqKey === wantKey
  const screenerStale =
    accountDirty || accId !== lastScreenerAccountId || curRev !== lastScreenerHoldingsRev || screenerStatus.value !== 'ready'
  if (!screenerInFlight && screenerStale) {
    fetchScreener()
  }
  const holdingsInFlight = holdingsStatus.value === 'loading' && holdingsReqAccId === accId && holdingsReqRev === curRev
  const holdingsStale =
    accountDirty || accId !== lastHoldingsAccountId || curRev !== lastHoldingsRev || holdingsStatus.value !== 'ready'
  if (!holdingsInFlight && holdingsStale) {
    loadAccountHoldings(accId === lastHoldingsAccountId && curRev !== lastHoldingsRev)
  }
  accountDirty = false
  nextTick(() => syncTableScroll())
})

onDeactivated(() => {
  isRouteActive.value = false
})

watch(() => filteredRows.value.length, () => {
  nextTick(() => syncTableScroll())
})

onMounted(() => {
  fetchScreener()
  loadAccountHoldings()
  loadStrategyLimits()
})
</script>

<style scoped>
.rps-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.strategy-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
}

.strategy-card {
  text-align: left;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: var(--card-bg);
  cursor: pointer;
  font-family: inherit;
  transition: border-color 0.15s ease, transform 0.12s ease, background 0.15s ease;
}

.strategy-card:hover {
  border-color: var(--primary-color);
  transform: translateY(-1px);
}

.strategy-card.is-active {
  border-color: var(--primary-color);
  background: rgba(10, 132, 255, 0.10);
  box-shadow: 0 0 0 1px rgba(10, 132, 255, 0.25);
}

.sc-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 4px;
}

.sc-name {
  font-size: 13.5px;
  font-weight: 700;
  color: var(--text-color);
}

.sc-count {
  font-size: 12px;
  font-weight: 700;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(239, 68, 68, 0.14);
  color: var(--danger-color, #ef4444);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
}

.sc-sub {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.4;
}

.rps-toolbar-card {
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: var(--card-bg);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.formula-banner {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
}

.formula-tag {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(10, 132, 255, 0.14);
  color: var(--primary-color);
}

.toolbar-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}

.toolbar-left, .toolbar-right {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.m-switcher {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 6px;
  border-radius: 6px;
  border: 1px solid var(--border-color);
}

.m-label {
  font-size: 11.5px;
  color: var(--text-muted);
  margin-right: 2px;
}

.m-btn {
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 600;
  padding: 2px 6px;
  border-radius: 4px;
  cursor: pointer;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
}

.m-btn.is-active {
  background: rgba(239, 68, 68, 0.16);
  color: var(--danger-color, #ef4444);
}

.meta-info {
  font-size: 12px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.rps-table-card {
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: var(--card-bg);
  padding: 8px;
  overflow: visible;
}

.rps-table :deep(.el-table__header th.el-table__cell),
.rps-table :deep(.el-table__header th.el-table__cell .cell) {
  text-align: center !important;
  justify-content: center;
}

.rps-table :deep(.el-table__row) {
  cursor: pointer;
}

.cell-stock { display: flex; flex-direction: column; align-items: flex-start; text-align: left; gap: 1px; }
.stock-name-row { display: flex; align-items: center; justify-content: flex-start; gap: 5px; }
.stock-name { font-weight: 600; font-size: 13px; color: var(--text-color); }
.stock-code { font-size: 11px; color: var(--text-muted); font-family: 'SF Mono', ui-monospace, monospace; }
.badge-held {
  font-size: 10px;
  font-weight: 600;
  padding: 0 5px;
  border-radius: 4px;
  background: rgba(5, 150, 105, 0.15);
  color: var(--success-color);
}

.cell-ind { display: flex; flex-direction: column; gap: 1px; cursor: pointer; }
.ind-l1 { font-size: 12.5px; font-weight: 600; color: var(--text-color); }
.ind-l1.is-active, .cell-ind:hover .ind-l1 { color: var(--primary-color); }
.ind-l2 { font-size: 11px; color: var(--text-muted); }

.cell-num { display: flex; flex-direction: column; align-items: flex-end; gap: 1px; }
.num-main { font-size: 13px; font-weight: 600; font-family: 'SF Mono', ui-monospace, monospace; }
.num-sub { font-size: 11px; font-family: 'SF Mono', ui-monospace, monospace; }
.mono-val { font-size: 12.5px; font-family: 'SF Mono', ui-monospace, monospace; }
.mono-sm { font-size: 11px; font-family: 'SF Mono', ui-monospace, monospace; }
.fw-bold { font-weight: 700; }

.rps-val {
  display: inline-block;
  min-width: 44px;
  text-align: right;
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 12.5px;
  font-weight: 600;
  font-family: 'SF Mono', ui-monospace, monospace;
}
.rps-strong {
  color: var(--danger-color, #ef4444);
  background: rgba(239, 68, 68, 0.14);
  font-weight: 700;
}
.rps-mid {
  color: var(--warning-color, #f59e0b);
}
.chg-up { color: var(--danger-color, #ef4444); }
.text-muted { color: var(--text-muted); }

.tag-list { display: flex; flex-wrap: wrap; gap: 4px; }
.match-tag {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(10, 132, 255, 0.12);
  color: var(--primary-color);
  white-space: nowrap;
}

.star-btn {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  cursor: pointer;
  padding: 4px;
  border-radius: 6px;
  font-size: 15px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.star-btn:hover { background: rgba(245, 158, 11, 0.12); color: #f59e0b; }
.star-btn.is-starred { color: #f59e0b; }

@media (max-width: 1100px) {
  .strategy-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 640px) {
  .strategy-grid {
    grid-template-columns: 1fr;
  }
}
</style>
