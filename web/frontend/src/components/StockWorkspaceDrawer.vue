<template>
  <el-drawer
    :model-value="visible"
    direction="rtl"
    :size="drawerSize"
    :with-header="false"
    destroy-on-close
    class="stock-workspace-drawer"
    @close="onClose"
  >
    <div v-if="activeStock" class="ws-shell">
      <!-- ══ 顶栏：股票身份 + 上/下一只导航 + 返回栈 + 关闭 ══ -->
      <header class="ws-header">
        <div class="ws-title-group">
          <button
            v-if="navStack.length > 0"
            type="button"
            class="ws-icon-btn"
            title="返回上一只查看的股票"
            @click="goBackInStack"
          >← 返回</button>
          <div class="ws-identity">
            <span class="ws-name">{{ activeStock.name }}</span>
            <span class="ws-code">{{ activeStock.ts_code }}</span>
            <span v-if="activeStock.industry_l1" class="ws-ind-tag">{{ activeStock.industry_l1 }}</span>
            <span v-if="currentHolding" class="ws-held-badge">已持仓</span>
          </div>
        </div>

        <div class="ws-nav-group">
          <div v-if="canStepList" class="ws-step-btns" title="支持键盘 ↑ / ↓ 连续切股">
            <button
              type="button"
              class="ws-step-btn"
              :disabled="!hasPrev"
              @click="stepStock(-1)"
            >↑ 上一只</button>
            <span class="ws-step-idx">{{ currentListIndex + 1 }} / {{ stockList.length }}</span>
            <button
              type="button"
              class="ws-step-btn"
              :disabled="!hasNext"
              @click="stepStock(1)"
            >↓ 下一只</button>
          </div>
          <button type="button" class="ws-close-btn" aria-label="关闭" @click="onClose">✕</button>
        </div>
      </header>

      <!-- ══ 主工作区：左图（~66%）+ 右决策栏（~34%） ══ -->
      <div class="ws-body">
        <!-- ── 左栏：K线 + PB 联动主舞台 ── -->
        <section ref="stageRef" class="ws-stage">
          <div class="ws-stage-bar">
            <div class="ws-stage-bar-left">
              <div class="ws-seg" role="tablist">
                <button
                  type="button"
                  role="tab"
                  class="ws-seg-btn"
                  :class="{ 'is-active': activeTab === 'linked' }"
                  @click="activeTab = 'linked'"
                >K线 · RPS · PB</button>
                <button
                  type="button"
                  role="tab"
                  class="ws-seg-btn"
                  :class="{ 'is-active': activeTab === 'valuation' }"
                  @click="activeTab = 'valuation'"
                >估值明细 (PB/PE)</button>
                <button
                  v-if="currentAccountId"
                  type="button"
                  role="tab"
                  class="ws-seg-btn"
                  :class="{ 'is-active': activeTab === 'transactions' }"
                  @click="activeTab = 'transactions'"
                >交易记录</button>
                <button
                  type="button"
                  role="tab"
                  class="ws-seg-btn"
                  :class="{ 'is-active': activeTab === 'ai' }"
                  @click="activeTab = 'ai'"
                >AI 分析</button>
              </div>
              <div v-if="activeTab === 'linked' || activeTab === 'valuation'" class="ws-seg ws-seg--compact" role="tablist" aria-label="时间范围">
                <button
                  v-for="opt in rangeOptions"
                  :key="opt.key"
                  type="button"
                  role="tab"
                  class="ws-seg-btn"
                  :class="{ 'is-active': chartRange === opt.key }"
                  @click="setChartRange(opt.key)"
                >{{ opt.label }}</button>
              </div>
            </div>
            <div v-if="activeTab === 'linked' && visibleExtremes" class="ws-extremes-bar">
              <span class="ws-ext-hi">高 <b>¥{{ visibleExtremes.high.toFixed(2) }}</b><small> ({{ visibleExtremes.highDate }})</small></span>
              <span class="ws-ext-lo">低 <b>¥{{ visibleExtremes.low.toFixed(2) }}</b><small> ({{ visibleExtremes.lowDate }})</small></span>
            </div>
          </div>

          <div class="ws-stage-content">
            <!-- Tab 1: K线（上） + RPS强度（中） + PB估值（下） 三图同屏联动 -->
            <div v-show="activeTab === 'linked'" class="ws-linked-wrap">
              <div v-if="chartsLoading" v-loading="true" class="ws-chart-loading"></div>
              <template v-else-if="klineData.length > 0">
                <div ref="klineChartRef" class="ws-kline-canvas"></div>
                <div class="ws-rps-toolbar">
                  <div class="ws-rps-toolbar-left">
                    <span class="ws-rps-title" title="陶博士欧奈尔股价相对强度（剔除上市未满一年新股，前复权涨幅横截面排名 0~100）">RPS强度</span>
                    <button
                      v-for="p in ALL_RPS_PERIODS"
                      :key="p"
                      type="button"
                      class="ws-rps-pill"
                      :class="{ 'is-active': rpsActivePeriods.includes(p) }"
                      :style="rpsActivePeriods.includes(p) ? { borderColor: RPS_PERIOD_META[p].color, color: RPS_PERIOD_META[p].color } : undefined"
                      @click="toggleRpsPeriod(p)"
                    >{{ p }}</button>
                    <span class="ws-rps-sep"></span>
                    <span class="ws-rps-m-lbl">红线M</span>
                    <button
                      v-for="m in RPS_THRESHOLD_OPTIONS"
                      :key="m"
                      type="button"
                      class="ws-rps-pill ws-rps-pill--m"
                      :class="{ 'is-active': rpsThreshold === m }"
                      @click="setRpsThreshold(m)"
                    >{{ m }}</button>
                  </div>
                  <div v-if="latestRps" class="ws-rps-latest">
                    <span
                      v-for="p in rpsActivePeriods"
                      :key="p"
                      class="ws-rps-kv"
                      :class="{ 'is-strong': latestRpsVal(p) != null && latestRpsVal(p)! >= rpsThreshold }"
                    >
                      <small>{{ p }}:</small>{{ latestRpsVal(p) != null ? latestRpsVal(p)!.toFixed(1) : '—' }}
                    </span>
                  </div>
                </div>
                <div ref="rpsSubChartRef" class="ws-rps-canvas"></div>
                <div ref="pbSubChartRef" class="ws-pb-canvas"></div>
              </template>
              <el-empty v-else :description="isDelistedStock(activeStock) ? '该股票已退市' : '暂无本地 K 线数据'" />
            </div>

            <!-- Tab 2: 完整估值走势 (股价 + PB + PE) -->
            <div v-show="activeTab === 'valuation'" class="ws-full-chart-wrap">
              <div v-if="chartsLoading" v-loading="true" class="ws-chart-loading"></div>
              <div v-else-if="valuationData.length > 0" ref="valuationChartRef" class="ws-val-canvas"></div>
              <el-empty v-else description="暂无估值走势数据" />
            </div>

            <!-- Tab 3: 交易记录 -->
            <div v-show="activeTab === 'transactions'" class="ws-trans-wrap">
              <div class="ws-trans-bar">
                <span class="ws-trans-count">共 {{ transactions.length }} 条记录</span>
                <button
                  type="button"
                  class="ws-trans-btn"
                  :disabled="rebuildLoading"
                  @click="rebuildHolding"
                >{{ rebuildLoading ? '计算中…' : '⟳ 重新计算持仓' }}</button>
              </div>
              <el-table v-if="transactions.length > 0" :data="transactions" size="small" class="ws-trans-table" v-loading="transLoading">
                <el-table-column prop="date" label="日期" width="106" />
                <el-table-column prop="trans_type" label="类型" width="68">
                  <template #default="{ row }">
                    <el-tag size="small" :type="getTransTagType(row.trans_type)">{{ getTransLabel(row.trans_type) }}</el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="price" label="价格" width="76" align="right" />
                <el-table-column label="数量" width="76" align="right">
                  <template #default="{ row }">{{ Math.abs(row.amount) }}</template>
                </el-table-column>
                <el-table-column label="金额" width="96" align="right">
                  <template #default="{ row }">¥{{ row.total_amt?.toLocaleString() }}</template>
                </el-table-column>
                <el-table-column label="佣金" width="84" align="right">
                  <template #default="{ row }">
                    <span
                      v-if="row.fee != null"
                      :title="row.fee_source === 'confirmed' && row.est_fee != null ? `券商正式确认（原暂估 ¥${Number(row.est_fee).toFixed(2)}）` : ''"
                    >
                      {{ Number(row.fee).toFixed(2) }}
                      <span
                        v-if="row.fee_source === 'estimated' && (row.trans_type === 'BUY' || row.trans_type === 'SELL')"
                        class="fee-est-badge"
                        title="暂估税费，导入券商正式流水后将自动核销替换"
                      >估</span>
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="印花税" width="86" align="right">
                  <template #default="{ row }">
                    <span
                      v-if="row.stamp_tax != null"
                      :title="row.fee_source === 'confirmed' && row.est_stamp_tax != null ? `券商正式确认（原暂估 ¥${Number(row.est_stamp_tax).toFixed(2)}）` : ''"
                    >
                      {{ Number(row.stamp_tax).toFixed(2) }}
                      <span
                        v-if="row.fee_source === 'estimated' && row.trans_type === 'SELL'"
                        class="fee-est-badge"
                        title="暂估税费，导入券商正式流水后将自动核销替换"
                      >估</span>
                    </span>
                  </template>
                </el-table-column>
                <el-table-column prop="remarks" label="备注" min-width="90" show-overflow-tooltip />
                <el-table-column label="操作" width="108" align="center">
                  <template #default="{ row }">
                    <div class="ws-trans-actions">
                      <button type="button" class="ws-trans-btn" @click="openEditTransaction(row)">修改</button>
                      <button type="button" class="ws-trans-btn ws-trans-btn--danger" @click="deleteTransaction(row)">删除</button>
                    </div>
                  </template>
                </el-table-column>
              </el-table>
              <el-empty v-else-if="!transLoading" description="当前账户暂无该股交易记录" />
            </div>

            <!-- Tab 4: AI 分析 -->
            <div v-show="activeTab === 'ai'" class="ws-ai-wrap">
              <div class="ws-ai-actions">
                <el-button
                  v-if="!aiAnalyzing"
                  size="small"
                  type="primary"
                  @click="runAiAnalysis(activeStock.ts_code, activeStock.name)"
                >开始分析</el-button>
                <el-button v-else size="small" type="danger" @click="stopAnalysis">停止</el-button>
              </div>
              <div v-if="aiError" class="ws-ai-err">{{ aiError }}</div>
              <pre v-if="aiResult" class="ws-ai-result">{{ aiResult }}</pre>
              <div v-else-if="aiAnalyzing" class="ws-ai-loading">正在分析中，请稍候...</div>
              <div v-else class="ws-ai-placeholder">点击「开始分析」调用本地模型生成该股投研简评。</div>
            </div>
          </div>
        </section>

        <!-- ── 右栏：固定决策面板 ── -->
        <aside class="ws-sidebar">
          <!-- 1. 现价与估值快照 -->
          <div class="ws-card">
            <div class="ws-price-row">
              <div class="ws-price-main">
                <span class="ws-price-val">{{ effectivePrice != null ? `¥${effectivePrice.toFixed(2)}` : '—' }}</span>
                <span v-if="activeStock.score != null" class="ws-score-pill" :class="scoreClass(activeStock.score)">
                  得分 {{ Math.round(activeStock.score) }}
                </span>
              </div>
              <div class="ws-metrics-row">
                <div class="ws-metrics-mini">
                  <span>PB <b>{{ effectivePb != null ? effectivePb.toFixed(2) : '—' }}</b><small v-if="activeStock.anchor_pb != null"> / 锚 {{ Number(activeStock.anchor_pb).toFixed(2) }}</small></span>
                  <span>PE <b>{{ effectivePe != null ? effectivePe.toFixed(1) : (activeStock.pe_is_loss ? '亏损' : '—') }}</b></span>
                  <span>ROE <b :style="{ color: effectiveRoe != null && effectiveRoe >= 12 ? '#16a34a' : effectiveRoe != null && effectiveRoe < 8 ? '#94a3b8' : '' }">{{ effectiveRoe != null ? `${effectiveRoe.toFixed(1)}%` : '—' }}</b></span>
                </div>
                <button
                  type="button"
                  class="ws-ext-btn"
                  title="在新标签页打开同花顺股票详情页"
                  @click="openThsStockPage(activeStock.ts_code)"
                >同花顺 ↗</button>
              </div>
            </div>
          </div>

          <!-- 2. 建议购买数量（核心决策卡） -->
          <div class="ws-card ws-card--buy">
            <div class="ws-card-head">
              <span>建议购买数量</span>
              <span class="ws-head-meta">{{ effectiveAccountName || '当前账户' }} · 三项约束</span>
            </div>
            <div class="ws-buy-hero">
              <span class="ws-buy-shares" :class="buyPlan.suggestedShares > 0 ? 'is-positive' : 'is-zero'">
                {{ buyPlan.suggestedShares > 0 ? `${buyPlan.suggestedShares.toLocaleString()} 股` : '0 股' }}
              </span>
              <span v-if="buyPlan.suggestedShares > 0" class="ws-buy-amt">
                约 ¥{{ fmtMoney(buyPlan.suggestedAmount) }}
              </span>
            </div>
            <div class="ws-buy-reason">{{ buyPlan.limitingReason }}</div>
            <div class="ws-constraints-grid">
              <div class="ws-c-item" :class="{ 'is-limit': buyPlan.limitingFactor === 'cash' }">
                <span class="ws-c-lbl">可用现金</span>
                <span class="ws-c-val">¥{{ fmtMoney(buyPlan.cashAmount) }}</span>
              </div>
              <div class="ws-c-item" :class="{ 'is-limit': buyPlan.limitingFactor === 'stock' }">
                <span class="ws-c-lbl">单股余量</span>
                <span class="ws-c-val">¥{{ fmtMoney(buyPlan.stockRoomAmount) }}</span>
              </div>
              <div class="ws-c-item" :class="{ 'is-limit': buyPlan.limitingFactor === 'industry' }">
                <span class="ws-c-lbl">行业余量</span>
                <span class="ws-c-val">¥{{ fmtMoney(buyPlan.industryRoomAmount) }}</span>
              </div>
            </div>
            <div v-if="effectivePrice != null" class="ws-trade-actions">
              <el-button
                type="primary"
                size="small"
                class="ws-buy-btn"
                @click="openBuyTrade"
              >
                记一笔买入{{ buyPlan.suggestedShares > 0 ? `（${buyPlan.suggestedShares.toLocaleString()} 股）` : '' }}
              </el-button>
              <el-button
                v-if="currentHolding && currentHolding.quantity > 0"
                type="warning"
                plain
                size="small"
                class="ws-sell-btn"
                @click="openSellTrade"
              >
                记一笔卖出
              </el-button>
            </div>
          </div>

          <!-- 3. 持有状态 & 一级行业仓位进度条 -->
          <div class="ws-card">
            <div class="ws-card-head">
              <span>仓位与行业占用</span>
              <span class="ws-head-meta">策略上限 {{ buyPlan.industryLimitPct.toFixed(1) }}%</span>
            </div>

            <div class="ws-pos-row">
              <span class="ws-pos-lbl">当前个股</span>
              <span v-if="currentHolding" class="ws-pos-val is-held">
                {{ (currentHolding.actual_weight * 100).toFixed(2) }}%
                <small>({{ currentHolding.quantity.toLocaleString() }}股 · ¥{{ fmtMoney(currentHolding.market_value) }})</small>
              </span>
              <span v-else class="ws-pos-val is-muted">暂未持有</span>
            </div>

            <div class="ws-ind-bar-wrap">
              <div class="ws-pos-row">
                <span class="ws-pos-lbl">{{ activeStock.industry_l1 || '未分类' }}行业</span>
                <span class="ws-pos-val" :class="industryOverLimit ? 'is-danger' : 'is-ok'">
                  {{ buyPlan.currentIndustryPct.toFixed(2) }}% / {{ buyPlan.industryLimitPct.toFixed(1) }}%
                </span>
              </div>
              <div class="ws-progress-track">
                <div
                  class="ws-progress-fill"
                  :class="industryOverLimit ? 'is-danger' : 'is-ok'"
                  :style="{ width: `${industryUsageBarPct}%` }"
                ></div>
              </div>
            </div>
          </div>

          <!-- 4. 同行业已持仓列表（支持点击原地跳转对比） -->
          <div class="ws-card ws-card--peers">
            <div class="ws-card-head">
              <span>同行业已持仓（{{ peerHoldings.length }} 只）</span>
              <span v-if="peerHoldings.length > 0" class="ws-head-meta">点击可切换对比</span>
            </div>
            <div v-if="peerHoldings.length > 0" class="ws-peer-list">
              <button
                v-for="p in peerHoldings"
                :key="p.ts_code"
                type="button"
                class="ws-peer-row"
                :class="{ 'is-self': p.ts_code === activeStock.ts_code }"
                @click="inspectPeer(p)"
              >
                <div class="ws-peer-left">
                  <span class="ws-peer-name">
                    {{ p.name }}
                    <span v-if="p.ts_code === activeStock.ts_code" class="ws-self-tag">当前</span>
                  </span>
                  <span class="ws-peer-code">{{ p.ts_code }}</span>
                </div>
                <div class="ws-peer-right">
                  <span class="ws-peer-w">{{ (p.actual_weight * 100).toFixed(2) }}%</span>
                  <span class="ws-peer-mv">¥{{ fmtMoney(p.market_value) }}</span>
                  <span
                    v-if="p.profit_pct != null"
                    class="ws-peer-pnl"
                    :class="p.profit_pct >= 0 ? 'chg-up' : 'chg-dn'"
                  >{{ p.profit_pct >= 0 ? '+' : '' }}{{ p.profit_pct.toFixed(1) }}%</span>
                </div>
              </button>
            </div>
            <div v-else class="ws-peer-empty">
              当前账户在「{{ activeStock.industry_l1 || '未分类' }}」行业暂无持仓，可作为新行业分散配置。
            </div>
          </div>
        </aside>
      </div>
    </div>
  </el-drawer>

  <!-- 快捷记一笔买入 / 修改交易弹窗 -->
  <TradeDialog
    v-model:visible="tradeDialogVisible"
    :stock="tradeTargetStock"
    :type="tradeDialogType"
    :prefill-form="tradePrefill"
    :edit-transaction-id="editingTransactionId"
    @success="onTradeSuccess"
  />
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onBeforeUnmount } from 'vue'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'
import api, { userMessage } from '../api'
import echarts, { type ECharts } from '../utils/echarts'
import { useAccountStore } from '../stores/account'
import { strategyService } from '../services/strategy'
import { useAiAnalysis } from '../composables/useAiAnalysis'
import { computeWatchlistBuyPlan, type HoldingBrief } from '../utils/watchlistBuyPlan'
import { isDelistedStock } from '../utils/stockStatus'
import {
  ALL_RPS_PERIODS,
  RPS_PERIOD_META,
  RPS_THRESHOLD_OPTIONS,
  buildRpsChartOption,
  type RpsPeriod,
  type RpsPoint,
} from '../utils/rpsChart'
import TradeDialog from './TradeDialog.vue'
import { getShanghaiDateString } from '../utils/date'

const props = withDefaults(
  defineProps<{
    visible: boolean
    context?: 'watchlist' | 'stock_pool' | 'holdings' | 't_trading' | 'archived'
    stock: any | null
    stockList?: any[]
    resolvePrice?: (row: any) => number | null
    accountName?: string
    totalAssets?: number
    cashBalance?: number
    holdings?: HoldingBrief[]
    maxIndustryPct?: number
    maxStockPct?: number
  }>(),
  {
    context: 'watchlist',
    stockList: () => [],
  }
)

const emit = defineEmits(['update:visible', 'selectStock', 'tradeSuccess'])

const accountStore = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(accountStore)
const selfHoldings = ref<HoldingBrief[]>([])
const selfTotalAssets = ref(0)
const selfCashBalance = ref(0)
const selfMaxIndustryPct = ref(3.0)
const selfMaxStockPct = ref<number | undefined>(undefined)

const effectiveAccountName = computed(() => props.accountName || currentAccount.value?.name || '')
const effectiveHoldings = computed<HoldingBrief[]>(() =>
  props.holdings !== undefined ? props.holdings : selfHoldings.value
)
const effectiveTotalAssets = computed(() =>
  props.totalAssets !== undefined ? props.totalAssets : selfTotalAssets.value
)
const effectiveCashBalance = computed(() =>
  props.cashBalance !== undefined ? props.cashBalance : selfCashBalance.value
)
const effectiveMaxIndustryPct = computed(() =>
  props.maxIndustryPct !== undefined ? props.maxIndustryPct : selfMaxIndustryPct.value
)
const effectiveMaxStockPct = computed(() =>
  props.maxStockPct !== undefined ? props.maxStockPct : selfMaxStockPct.value
)

let contextFetchToken = 0

async function loadFallbackAccountContext() {
  const token = ++contextFetchToken
  if (props.holdings !== undefined) return
  const accId = currentAccountId.value
  if (!accId) {
    selfHoldings.value = []
    selfTotalAssets.value = 0
    selfCashBalance.value = 0
    return
  }
  try {
    const [hRes, sRes] = await Promise.all([
      api.get(`/api/analysis/holdings/${encodeURIComponent(accId)}`).catch(() => null),
      strategyService.getConfig('dashu_v1').catch(() => null),
    ])
    if (token !== contextFetchToken || currentAccountId.value !== accId || !props.visible) {
      return
    }
    if (hRes?.data?.status === 'success') {
      const reserveCash = Math.max(0, Number(hRes.data.reserve_cash ?? currentAccount.value?.reserve_cash ?? 0))
      const cashBalance = Number(hRes.data.cash_balance ?? currentAccount.value?.cash_balance ?? 0)
      const totalAssets = Number(hRes.data.effective_total_assets ?? ((hRes.data.total_assets ?? 0) + reserveCash))
      selfTotalAssets.value = totalAssets
      selfCashBalance.value = cashBalance + reserveCash
      const list = Array.isArray(hRes.data.holdings) ? hRes.data.holdings : []
      selfHoldings.value = list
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
    }
    const pl = sRes?.data?.data?.config?.buy_rules?.position_limits
    if (pl?.max_industry_pct != null) selfMaxIndustryPct.value = Number(pl.max_industry_pct)
    if (pl?.max_stock_pct != null) selfMaxStockPct.value = Number(pl.max_stock_pct)
  } catch {
    // 静默
  }
}

const { aiAnalyzing, aiResult, aiError, runAiAnalysis, stopAnalysis } = useAiAnalysis()

// 支持原地跳转查看同行业持仓，并保留返回栈
const overrideStock = ref<any | null>(null)
const navStack = ref<any[]>([])
const activeStock = computed(() => overrideStock.value || props.stock || null)

const activeTab = ref<'linked' | 'valuation' | 'transactions' | 'ai'>('linked')
type ChartRangeKey = '1y' | '3y' | '5y' | 'all'
const rangeOptions: { key: ChartRangeKey; label: string; tradingDays: number }[] = [
  { key: '1y', label: '近1年', tradingDays: 252 },
  { key: '3y', label: '近3年', tradingDays: 756 },
  { key: '5y', label: '近5年', tradingDays: 1260 },
  { key: 'all', label: '全部', tradingDays: 0 },
]
const chartRange = ref<ChartRangeKey>('1y')
const visibleExtremes = ref<{ high: number; highDate: string; low: number; lowDate: string } | null>(null)
const chartsLoading = ref(false)
const klineData = ref<any[]>([])
const rpsData = ref<RpsPoint[]>([])
const valuationData = ref<any[]>([])
const livePrice = ref<number | null>(null)
const rpsActivePeriods = ref<RpsPeriod[]>([50, 120, 250])
const rpsThreshold = ref<number>(90)

const latestRps = computed<RpsPoint | null>(() =>
  rpsData.value.length > 0 ? (rpsData.value[rpsData.value.length - 1] ?? null) : null
)
function latestRpsVal(p: RpsPeriod): number | null {
  const rec = latestRps.value
  if (!rec) return null
  const v = rec[RPS_PERIOD_META[p].field]
  return typeof v === 'number' && Number.isFinite(v) ? v : null
}

const stageRef = ref<HTMLElement | null>(null)
const klineChartRef = ref<HTMLElement | null>(null)
const rpsSubChartRef = ref<HTMLElement | null>(null)
const pbSubChartRef = ref<HTMLElement | null>(null)
const valuationChartRef = ref<HTMLElement | null>(null)
let klineChart: ECharts | null = null
let rpsSubChart: ECharts | null = null
let pbSubChart: ECharts | null = null
let valuationChart: ECharts | null = null
let stageResizeObserver: ResizeObserver | null = null
let resizeRafId: number | null = null

const scheduleChartsResize = () => {
  if (resizeRafId != null) cancelAnimationFrame(resizeRafId)
  resizeRafId = requestAnimationFrame(() => {
    resizeRafId = null
    klineChart?.resize()
    rpsSubChart?.resize()
    pbSubChart?.resize()
    valuationChart?.resize()
  })
}

const bindStageResizeObserver = () => {
  stageResizeObserver?.disconnect()
  stageResizeObserver = null
  if (!stageRef.value || typeof ResizeObserver === 'undefined') return
  stageResizeObserver = new ResizeObserver(() => {
    scheduleChartsResize()
  })
  stageResizeObserver.observe(stageRef.value)
}

const isMobile = ref(typeof window !== 'undefined' ? window.innerWidth <= 900 : false)
// 桌面端自适应浏览器窗口：紧贴左侧 220px 侧边栏铺满整个主内容区（兼容 1080p / 2K / 4K）；移动端全屏
const drawerSize = computed(() => (isMobile.value ? '100%' : 'calc(100vw - 220px)'))

const getCssVar = (name: string) =>
  getComputedStyle(document.documentElement).getPropertyValue(name).trim()

const currentListIndex = computed(() => {
  if (!activeStock.value || !props.stockList?.length) return -1
  return props.stockList.findIndex((item) => item?.ts_code === activeStock.value.ts_code)
})
const canStepList = computed(() => currentListIndex.value >= 0 && props.stockList.length > 1)
const hasPrev = computed(() => currentListIndex.value > 0)
const hasNext = computed(() => currentListIndex.value >= 0 && currentListIndex.value < props.stockList.length - 1)

function stepStock(delta: number) {
  const nextIdx = currentListIndex.value + delta
  if (nextIdx < 0 || nextIdx >= props.stockList.length) return
  overrideStock.value = null
  navStack.value = []
  emit('selectStock', props.stockList[nextIdx])
}

function inspectPeer(peer: HoldingBrief) {
  if (!activeStock.value || peer.ts_code === activeStock.value.ts_code) return
  // 若该股就在当前列表中，直接跳转并记录返回栈
  navStack.value.push(activeStock.value)
  const inList = props.stockList.find((item) => item?.ts_code === peer.ts_code)
  overrideStock.value = inList || {
    ts_code: peer.ts_code,
    name: peer.name,
    industry_l1: peer.industry_l1 || activeStock.value.industry_l1,
    industry: peer.industry,
    latest: peer.quantity > 0 ? peer.market_value / peer.quantity : null,
  }
}

function goBackInStack() {
  if (navStack.value.length === 0) return
  const prev = navStack.value.pop()
  overrideStock.value = prev?.ts_code === props.stock?.ts_code ? null : prev
}

function openThsStockPage(tsCode?: string) {
  if (!tsCode) return
  const upper = String(tsCode).trim().toUpperCase()
  const [rawCode, market] = upper.split('.')
  if (!rawCode) return
  let url = `https://stockpage.10jqka.com.cn/${rawCode}/`
  if (market === 'HK') {
    const hkNum = rawCode.replace(/^0+/, '').padStart(4, '0')
    url = `https://stockpage.10jqka.com.cn/HK${hkNum}/`
  }
  window.open(url, '_blank', 'noopener,noreferrer')
}

const effectivePrice = computed<number | null>(() => {
  if (livePrice.value != null && livePrice.value > 0) return livePrice.value
  const s = activeStock.value
  if (!s) return null
  if (props.resolvePrice) {
    const p = props.resolvePrice(s)
    if (p != null && p > 0) return p
  }
  const fallback = s.price ?? s.latest ?? s.current_price ?? null
  return fallback != null && Number(fallback) > 0 ? Number(fallback) : null
})

const effectivePb = computed<number | null>(() => {
  const s = activeStock.value
  if (s?.pb != null && Number.isFinite(Number(s.pb))) return Number(s.pb)
  // 当前估值缺失时保持未知，历史曲线不能替代当前已验证估值。
  return null
})

const effectivePe = computed<number | null>(() => {
  const s = activeStock.value
  const raw = s && 'pe_ttm' in s ? s.pe_ttm : s?.pe
  if (raw != null && Number.isFinite(Number(raw))) return Number(raw)
  return null
})

const effectiveRoe = computed<number | null>(() => {
  const s = activeStock.value
  if (s?.roe_ttm != null && Number.isFinite(Number(s.roe_ttm))) return Number(s.roe_ttm)
  if (effectivePb.value != null && effectivePe.value != null && effectivePb.value > 0 && effectivePe.value > 0) {
    return Math.round((effectivePb.value / effectivePe.value) * 1000) / 10
  }
  return null
})

const currentHolding = computed<HoldingBrief | null>(() => {
  if (!activeStock.value?.ts_code) return null
  return effectiveHoldings.value.find((h) => h.ts_code === activeStock.value.ts_code && h.quantity > 0) || null
})

const peerHoldings = computed<HoldingBrief[]>(() => {
  const l1 = activeStock.value?.industry_l1 || activeStock.value?.tdx_l1
  if (!l1) return currentHolding.value ? [currentHolding.value] : []
  return effectiveHoldings.value
    .filter((h) => h.quantity > 0 && h.industry_l1 === l1)
    .sort((a, b) => (b.market_value || 0) - (a.market_value || 0))
})

const industryMarketValue = computed(() =>
  peerHoldings.value.reduce((sum, h) => sum + (Number(h.market_value) || 0), 0)
)

const buyPlan = computed(() =>
  computeWatchlistBuyPlan({
    price: effectivePrice.value,
    totalAssets: effectiveTotalAssets.value,
    cashBalance: effectiveCashBalance.value,
    holdingMarketValue: currentHolding.value?.market_value || 0,
    industryMarketValue: industryMarketValue.value,
    maxIndustryPct: effectiveMaxIndustryPct.value,
    maxStockPct: effectiveMaxStockPct.value,
  })
)

const industryOverLimit = computed(
  () => buyPlan.value.currentIndustryPct > buyPlan.value.industryLimitPct + 0.001
)

const industryUsageBarPct = computed(() => {
  if (buyPlan.value.industryLimitPct <= 0) return 0
  return Math.min(100, (buyPlan.value.currentIndustryPct / buyPlan.value.industryLimitPct) * 100)
})

function scoreClass(score: number): string {
  if (score >= 80) return 'score-high'
  if (score >= 60) return 'score-mid'
  return 'score-low'
}

function fmtMoney(v: number): string {
  if (!Number.isFinite(v)) return '0'
  if (Math.abs(v) >= 10000) return `${(v / 10000).toFixed(2)}万`
  return v.toLocaleString('zh-CN', { maximumFractionDigits: 0 })
}

// ── 快捷买入 / 交易记录编辑 ──
const tradeDialogVisible = ref(false)
const tradeDialogType = ref<'BUY' | 'SELL' | 'SPLIT' | 'RIGHTS' | 'DIVIDEND' | 'DIVIDEND_TAX' | 'TRANSFER_OUT'>('BUY')
const editingTransactionId = ref<number | null>(null)
const tradePrefill = ref<{ price: number; amount: number; date: string; remarks: string; price_currency?: string; fx_rate?: number; total_amt?: number } | undefined>(undefined)
const tradeTargetStock = computed(() => {
  if (!activeStock.value) return null
  return {
    ts_code: activeStock.value.ts_code,
    name: activeStock.value.name,
    price: effectivePrice.value ?? 0,
    quantity: currentHolding.value?.quantity ?? 0,
    pb: effectivePb.value ?? undefined,
  }
})

// 交易弹窗打开时固定其写入账户，避免回包前切换账户导致持仓版本失效到错误账户
let tradeDialogAccountId = ''
watch(tradeDialogVisible, (vis) => {
  if (vis) tradeDialogAccountId = currentAccountId.value || ''
  else editingTransactionId.value = null
})

function openBuyTrade() {
  if (!activeStock.value || effectivePrice.value == null) return
  editingTransactionId.value = null
  tradeDialogType.value = 'BUY'
  tradePrefill.value = {
    price: Number(effectivePrice.value.toFixed(2)),
    amount: buyPlan.value.suggestedShares > 0 ? buyPlan.value.suggestedShares : 100,
    date: getShanghaiDateString(),
    remarks: '投研工作台买入',
  }
  tradeDialogVisible.value = true
}

function openSellTrade() {
  if (!activeStock.value || effectivePrice.value == null || !currentHolding.value || currentHolding.value.quantity <= 0) return
  editingTransactionId.value = null
  tradeDialogType.value = 'SELL'
  tradePrefill.value = {
    price: Number(effectivePrice.value.toFixed(2)),
    amount: Math.min(currentHolding.value.quantity, 100),
    date: getShanghaiDateString(),
    remarks: '投研工作台卖出',
  }
  tradeDialogVisible.value = true
}

const transactions = ref<any[]>([])
const transLoading = ref(false)
const rebuildLoading = ref(false)
let transFetchToken = 0

async function loadTransactions(code: string) {
  const token = ++transFetchToken
  const accId = currentAccountId.value
  transactions.value = []
  if (!accId || !code) {
    transLoading.value = false
    return
  }
  transLoading.value = true
  try {
    const res = await api.get(`/api/transactions/${encodeURIComponent(accId)}`, { params: { ts_code: code } })
    if (token !== transFetchToken || currentAccountId.value !== accId || activeStock.value?.ts_code !== code) {
      return
    }
    transactions.value = res.data?.status === 'success' && Array.isArray(res.data.data) ? res.data.data : []
  } catch {
    if (token === transFetchToken) transactions.value = []
  } finally {
    if (token === transFetchToken) transLoading.value = false
  }
}

function getTransTagType(type: string) {
  const map: Record<string, string> = { BUY: 'success', SELL: 'warning', SPLIT: 'primary', RIGHTS: '', DIVIDEND: 'danger', DIVIDEND_TAX: 'info', TRANSFER_OUT: 'info' }
  return map[type] || 'info'
}

function getTransLabel(type: string) {
  const map: Record<string, string> = { BUY: '买入', SELL: '卖出', SPLIT: '送股', RIGHTS: '配股', DIVIDEND: '分红', DIVIDEND_TAX: '扣税', TRANSFER_OUT: '转出' }
  return map[type] || type
}

function openEditTransaction(row: any) {
  editingTransactionId.value = row.id
  tradeDialogType.value = row.trans_type
  tradePrefill.value = {
    price: Math.abs(row.price),
    amount: row.trans_type === 'SPLIT' ? row.amount : Math.abs(row.amount),
    date: row.date,
    remarks: row.remarks || '',
    price_currency: row.price_currency || undefined,
    fx_rate: row.fx_rate || undefined,
    total_amt: row.total_amt != null ? Number(row.total_amt) : undefined,
  }
  tradeDialogVisible.value = true
}

async function deleteTransaction(row: any) {
  // 确认框打开前固定写入账户：优先使用交易行自带账户
  const affectedAccId = String(row?.account_id || currentAccountId.value || '')
  try {
    await ElMessageBox.confirm(
      `确认删除这条 ${getTransLabel(row.trans_type)} 记录（${row.date}，¥${row.price} × ${Math.abs(row.amount)} 股）？此操作会反向恢复持仓和资金。`,
      '删除交易记录',
      { confirmButtonText: '确认删除', cancelButtonText: '取消', type: 'warning' }
    )
    const res = await api.delete(`/api/transactions/${row.id}`)
    // 写入成功后立即失效持仓版本，再独立刷新交易列表
    emit('tradeSuccess', affectedAccId)
    if (res.data?.holdings_rebuilt === false) {
      ElMessage({ type: 'warning', message: res.data.warning, duration: 0, showClose: true })
    } else {
      ElMessage.success('已删除，持仓已自动还原')
    }
    if (activeStock.value?.ts_code) await loadTransactions(activeStock.value.ts_code)
    loadFallbackAccountContext()
  } catch (e: any) {
    if (e === 'cancel' || e === 'close') return
    ElMessage.error(userMessage(e, '删除失败'))
  }
}

async function rebuildHolding() {
  if (!activeStock.value?.ts_code || !currentAccountId.value) return
  rebuildLoading.value = true
  const affectedAccId = currentAccountId.value
  try {
    const res = await api.post(`/api/holdings/${encodeURIComponent(affectedAccId)}/${encodeURIComponent(activeStock.value.ts_code)}/rebuild`)
    if (res.data?.status === 'success') {
      emit('tradeSuccess', affectedAccId)
      ElMessage.success(`持仓已重新计算：${res.data.quantity} 股，成本价 ¥${res.data.cost_price}`)
      if (activeStock.value?.ts_code) await loadTransactions(activeStock.value.ts_code)
      loadFallbackAccountContext()
    }
  } catch (e: any) {
    ElMessage.error(userMessage(e, '重新计算失败'))
  } finally {
    rebuildLoading.value = false
  }
}

function onTradeSuccess(payload?: { account_id?: string }) {
  if (activeStock.value?.ts_code && activeTab.value === 'transactions') {
    loadTransactions(activeStock.value.ts_code)
  }
  loadFallbackAccountContext()
  emit('tradeSuccess', payload?.account_id || tradeDialogAccountId || currentAccountId.value)
}

// ── ECharts 渲染（K线 + RPS + PB 三图联动） ──
const disposeCharts = () => {
  klineChart?.dispose()
  klineChart = null
  rpsSubChart?.dispose()
  rpsSubChart = null
  pbSubChart?.dispose()
  pbSubChart = null
  valuationChart?.dispose()
  valuationChart = null
}

const computeRangeStartIndex = (total: number, range: ChartRangeKey): number => {
  if (total <= 1 || range === 'all') return 0
  const opt = rangeOptions.find((o) => o.key === range)
  if (!opt || opt.tradingDays <= 0 || total <= opt.tradingDays) return 0
  return total - opt.tradingDays
}

const calcExtremesInSlice = (startIdx: number, endIdx: number) => {
  const list = klineData.value
  if (!list.length) return null
  const lo = Math.max(0, Math.min(startIdx, list.length - 1))
  const hi = Math.max(lo, Math.min(endIdx, list.length - 1))
  let maxVal = -Infinity
  let maxIdx = lo
  let minVal = Infinity
  let minIdx = lo
  for (let i = lo; i <= hi; i++) {
    const h = Number(list[i].high)
    const l = Number(list[i].low)
    if (Number.isFinite(h) && h > maxVal) {
      maxVal = h
      maxIdx = i
    }
    if (Number.isFinite(l) && l < minVal) {
      minVal = l
      minIdx = i
    }
  }
  if (!Number.isFinite(maxVal) || !Number.isFinite(minVal)) return null
  return {
    high: maxVal,
    highDate: list[maxIdx].date,
    highIdx: maxIdx,
    low: minVal,
    lowDate: list[minIdx].date,
    lowIdx: minIdx,
  }
}

const calcRecentLow = (years: number): { low: number; date: string; idx: number } | null => {
  const list = klineData.value
  if (!list.length) return null
  const lastDate = String(list[list.length - 1]?.date || '')
  if (lastDate.length < 10) return null
  const y = Number(lastDate.slice(0, 4))
  if (!Number.isFinite(y)) return null
  const cutoff = `${y - years}${lastDate.slice(4)}`
  let minVal = Infinity
  let minIdx = -1
  for (let i = list.length - 1; i >= 0; i--) {
    const dt = String(list[i]?.date || '')
    if (dt < cutoff) break
    const l = Number(list[i]?.low)
    if (Number.isFinite(l) && l < minVal) {
      minVal = l
      minIdx = i
    }
  }
  if (minIdx < 0 || !Number.isFinite(minVal)) return null
  return { low: minVal, date: list[minIdx].date, idx: minIdx }
}

const getVisibleSpanDays = (startIdx: number, endIdx: number): number => {
  const list = klineData.value
  if (!list.length) return 0
  const lo = Math.max(0, Math.min(startIdx, list.length - 1))
  const hi = Math.max(lo, Math.min(endIdx, list.length - 1))
  const d0 = String(list[lo]?.date || '')
  const d1 = String(list[hi]?.date || '')
  if (d0.length >= 10 && d1.length >= 10) {
    const t0 = Date.parse(d0)
    const t1 = Date.parse(d1)
    if (Number.isFinite(t0) && Number.isFinite(t1)) {
      return Math.max(0, (t1 - t0) / 86400000)
    }
  }
  return Math.max(0, hi - lo + 1) * 1.45
}

const buildExtremesMarkPoint = (
  ext: ReturnType<typeof calcExtremesInSlice>,
  colorUp: string,
  colorDown: string,
  startIdx: number,
  endIdx: number
) => {
  if (!ext) return { data: [] }
  const data: any[] = [
    {
      name: '区间最高',
      coord: [ext.highDate, ext.high],
      value: ext.high,
      symbol: 'circle',
      symbolSize: 6,
      itemStyle: { color: colorUp },
      label: {
        show: true,
        position: 'top',
        distance: 4,
        formatter: `高 ¥${ext.high.toFixed(2)}`,
        color: colorUp,
        fontSize: 11,
        fontWeight: 600,
        backgroundColor: 'rgba(15, 23, 42, 0.72)',
        padding: [2, 5],
        borderRadius: 3,
      },
    },
  ]

  // 根据当前可视区间实际自然日跨度决定是否叠加 1年低（>1年）与 3年低（>=3年）
  const spanDays = getVisibleSpanDays(startIdx, endIdx)
  const show1y = spanDays > 375
  const show3y = spanDays >= 1060 || ((chartRange.value === '3y' || chartRange.value === '5y' || chartRange.value === 'all') && spanDays >= 1000)

  const low1yRaw = show1y ? calcRecentLow(1) : null
  const low3yRaw = show3y ? calcRecentLow(3) : null
  const low1y = low1yRaw && low1yRaw.idx >= startIdx && low1yRaw.idx <= endIdx ? low1yRaw : null
  const low3y = low3yRaw && low3yRaw.idx >= startIdx && low3yRaw.idx <= endIdx ? low3yRaw : null

  // 按 K 线索引聚合低点，同一根 K 线重合多个低点时上下分行展示（rich 样式保留各自颜色）
  const groupedLows = new Map<number, { date: string; low: number; lines: Array<{ styleKey: string; text: string; color: string }> }>()
  const pushLow = (idx: number, date: string, low: number, styleKey: string, text: string, color: string) => {
    const existing = groupedLows.get(idx)
    if (existing) {
      existing.lines.push({ styleKey, text, color })
    } else {
      groupedLows.set(idx, { date, low, lines: [{ styleKey, text, color }] })
    }
  }

  pushLow(ext.lowIdx, ext.lowDate, ext.low, 'slice', `低 ¥${ext.low.toFixed(2)}`, colorDown)
  if (low3y) {
    pushLow(low3y.idx, low3y.date, low3y.low, 'y3', `3年低 ¥${low3y.low.toFixed(2)}`, '#f59e0b')
  }
  if (low1y) {
    pushLow(low1y.idx, low1y.date, low1y.low, 'y1', `1年低 ¥${low1y.low.toFixed(2)}`, '#38bdf8')
  }

  for (const [, grp] of groupedLows) {
    const isSpecial = grp.lines.some((l) => l.styleKey !== 'slice')
    const primaryColor = grp.lines[grp.lines.length - 1]?.color || colorDown
    const richText = grp.lines.map((l) => `{${l.styleKey}|${l.text}}`).join('\n')
    data.push({
      name: grp.lines.map((l) => l.text).join(' / '),
      coord: [grp.date, grp.low],
      value: grp.low,
      symbol: isSpecial ? 'diamond' : 'circle',
      symbolSize: isSpecial ? 8 : 6,
      itemStyle: { color: primaryColor },
      label: {
        show: true,
        position: 'bottom',
        distance: 4,
        formatter: richText,
        backgroundColor: 'rgba(15, 23, 42, 0.82)',
        padding: [3, 6],
        borderRadius: 4,
        rich: {
          slice: { color: colorDown, fontSize: 11, fontWeight: 600, lineHeight: 15 },
          y3: { color: '#f59e0b', fontSize: 11, fontWeight: 600, lineHeight: 15 },
          y1: { color: '#38bdf8', fontSize: 11, fontWeight: 600, lineHeight: 15 },
        },
      },
    })
  }

  return {
    symbol: 'pin',
    symbolSize: 10,
    silent: true,
    animation: false,
    data,
  }
}

let zoomUpdateRaf: number | null = null
const syncVisibleExtremesFromChart = (chart: ECharts | null, colorUp: string, colorDown: string) => {
  if (!chart || !klineChart || klineData.value.length === 0) return
  if (zoomUpdateRaf != null) cancelAnimationFrame(zoomUpdateRaf)
  zoomUpdateRaf = requestAnimationFrame(() => {
    zoomUpdateRaf = null
    if (!klineChart || klineData.value.length === 0) return
    const opt: any = chart.getOption()
    const dz = opt?.dataZoom?.[0]
    const total = klineData.value.length
    let startIdx = 0
    let endIdx = total - 1
    if (dz) {
      if (typeof dz.startValue === 'number' && typeof dz.endValue === 'number') {
        startIdx = Math.round(dz.startValue)
        endIdx = Math.round(dz.endValue)
      } else if (typeof dz.start === 'number' && typeof dz.end === 'number') {
        startIdx = Math.floor((dz.start / 100) * (total - 1))
        endIdx = Math.ceil((dz.end / 100) * (total - 1))
      }
    }
    const ext = calcExtremesInSlice(startIdx, endIdx)
    if (ext) {
      visibleExtremes.value = {
        high: ext.high,
        highDate: ext.highDate,
        low: ext.low,
        lowDate: ext.lowDate,
      }
      klineChart.setOption({
        series: [{ id: 'kline-main', markPoint: buildExtremesMarkPoint(ext, colorUp, colorDown, startIdx, endIdx) }],
      })
    }
  })
}

function setChartRange(range: ChartRangeKey) {
  chartRange.value = range
  if (activeTab.value === 'linked' && klineData.value.length > 0) {
    initLinkedCharts()
  } else if (activeTab.value === 'valuation' && valuationData.value.length > 0) {
    initValuationChart()
  }
}

function getCurrentZoomIndices(): { startIdx: number; endIdx: number } {
  const total = klineData.value.length
  const fallbackStart = computeRangeStartIndex(total, chartRange.value)
  const fallbackEnd = Math.max(0, total - 1)
  if (!klineChart) return { startIdx: fallbackStart, endIdx: fallbackEnd }
  const opt: any = klineChart.getOption()
  const dz = opt?.dataZoom?.[0]
  if (dz && typeof dz.startValue === 'number' && typeof dz.endValue === 'number') {
    return { startIdx: Math.round(dz.startValue), endIdx: Math.round(dz.endValue) }
  }
  return { startIdx: fallbackStart, endIdx: fallbackEnd }
}

const renderRpsSubChart = (startIdx?: number, endIdx?: number) => {
  if (!rpsSubChartRef.value || klineData.value.length === 0) return
  const dates = klineData.value.map((d: any) => d.date)
  const colorUp = getCssVar('--color-up') || '#ef4444'
  const colorDown = getCssVar('--color-down') || '#22c55e'
  const range =
    startIdx != null && endIdx != null
      ? { startIdx, endIdx }
      : getCurrentZoomIndices()

  if (!rpsSubChart) {
    rpsSubChart = echarts.init(rpsSubChartRef.value as HTMLDivElement)
    rpsSubChart.group = 'ws-linked-group'
    rpsSubChart.on('datazoom', () => syncVisibleExtremesFromChart(rpsSubChart, colorUp, colorDown))
  }
  rpsSubChart.setOption(
    buildRpsChartOption({
      dates,
      rpsData: rpsData.value,
      activePeriods: rpsActivePeriods.value,
      threshold: rpsThreshold.value,
      startValue: range.startIdx,
      endValue: range.endIdx,
      gridLeft: 54,
      gridRight: 20,
      highlightColor: colorUp,
    }),
    true
  )
}

function toggleRpsPeriod(p: RpsPeriod) {
  const cur = rpsActivePeriods.value
  if (cur.includes(p)) {
    if (cur.length <= 1) return
    rpsActivePeriods.value = cur.filter((x) => x !== p)
  } else {
    rpsActivePeriods.value = ALL_RPS_PERIODS.filter((x) => x === p || cur.includes(x))
  }
  renderRpsSubChart()
}

function setRpsThreshold(m: number) {
  rpsThreshold.value = m
  renderRpsSubChart()
}

const initLinkedCharts = () => {
  if (!klineChartRef.value || klineData.value.length === 0) return
  if (klineChart) klineChart.dispose()
  if (rpsSubChart) {
    rpsSubChart.dispose()
    rpsSubChart = null
  }
  if (pbSubChart) pbSubChart.dispose()

  const total = klineData.value.length
  const startIdx = computeRangeStartIndex(total, chartRange.value)
  const endIdx = total - 1
  const dates = klineData.value.map((d: any) => d.date)
  const ohlc = klineData.value.map((d: any) => [d.open, d.close, d.low, d.high])
  const volumes = klineData.value.map((d: any) => d.volume)
  const colorUp = getCssVar('--color-up') || '#ef4444'
  const colorDown = getCssVar('--color-down') || '#22c55e'
  const volumeColors = klineData.value.map((d: any) => (d.close >= d.open ? colorUp : colorDown))

  const initExt = calcExtremesInSlice(startIdx, endIdx)
  visibleExtremes.value = initExt
    ? { high: initExt.high, highDate: initExt.highDate, low: initExt.low, lowDate: initExt.lowDate }
    : null

  const costPrice = currentHolding.value?.cost
  const costLine =
    costPrice && costPrice > 0
      ? [{
          yAxis: costPrice,
          lineStyle: { color: '#f59e0b', type: 'dashed', width: 1.5 },
          label: { formatter: `持仓成本 ¥${Number(costPrice).toFixed(2)}`, position: 'insideEndTop', color: '#f59e0b', fontSize: 11 },
        }]
      : []

  klineChart = echarts.init(klineChartRef.value as HTMLDivElement)
  klineChart.group = 'ws-linked-group'
  klineChart.setOption({
    animation: false,
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross' },
      formatter: (params: any) => {
        if (!params || !params.length) return ''
        const idx = params[0].dataIndex
        const row = klineData.value[idx]
        if (!row) return ''
        const prevClose = idx > 0 ? Number(klineData.value[idx - 1]?.close) : null
        const chgStr =
          prevClose && Number.isFinite(prevClose) && prevClose !== 0
            ? (() => {
                const pct = ((Number(row.close) - prevClose) / Math.abs(prevClose)) * 100
                return ` (${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%)`
              })()
            : ''
        return (
          `<b>${row.date}</b> <span style="opacity:0.65;font-size:11px">前复权</span>` +
          `<br/>开盘: ${Number(row.open).toFixed(2)} &nbsp; 收盘: ${Number(row.close).toFixed(2)}${chgStr}` +
          `<br/>最低: ${Number(row.low).toFixed(2)} &nbsp; 最高: ${Number(row.high).toFixed(2)}` +
          `<br/>成交量: ${(Number(row.volume) || 0).toLocaleString()}`
        )
      },
    },
    grid: [
      { left: 54, right: 20, top: 20, height: '74%' },
      { left: 54, right: 20, top: '86%', height: '10%' },
    ],
    xAxis: [
      { type: 'category', data: dates, gridIndex: 0, axisLabel: { show: false } },
      { type: 'category', data: dates, gridIndex: 1, axisLabel: { show: false } },
    ],
    yAxis: [
      { type: 'value', gridIndex: 0, scale: true, splitArea: { show: true } },
      { type: 'value', gridIndex: 1, splitNumber: 2, axisLabel: { show: false } },
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], startValue: startIdx, endValue: endIdx },
    ],
    series: [
      {
        id: 'kline-main',
        type: 'candlestick',
        data: ohlc,
        xAxisIndex: 0,
        yAxisIndex: 0,
        itemStyle: { color: colorUp, color0: colorDown, borderColor: colorUp, borderColor0: colorDown },
        markLine: costLine.length > 0 ? { silent: true, symbol: 'none', data: costLine } : undefined,
        markPoint: buildExtremesMarkPoint(initExt, colorUp, colorDown, startIdx, endIdx),
      },
      {
        type: 'bar',
        data: volumes.map((v: number, i: number) => ({ value: v, itemStyle: { color: volumeColors[i], opacity: 0.45 } })),
        xAxisIndex: 1,
        yAxisIndex: 1,
      },
    ],
  })

  klineChart.on('datazoom', () => syncVisibleExtremesFromChart(klineChart, colorUp, colorDown))

  // 中间 RPS 强度曲线（与 K 线共用日期轴 dates）
  renderRpsSubChart(startIdx, endIdx)

  // 下方 PB 走势与 K 线共用完全相同的日期轴 dates，实现 1:1 十字光标与缩放联动
  if (pbSubChartRef.value) {
    const valByDate = new Map<string, number | null>()
    for (const row of valuationData.value) {
      valByDate.set(row.date, row.pb != null ? Math.round(Number(row.pb) * 100) / 100 : null)
    }
    const pbSeries = dates.map((d: string) => valByDate.get(d) ?? null)
    const anchorPb = activeStock.value?.anchor_pb
    const anchorLine =
      anchorPb != null && Number(anchorPb) > 0
        ? [{
            yAxis: Number(anchorPb),
            lineStyle: { color: '#f59e0b', type: 'dashed', width: 1 },
            label: { formatter: `行业PB锚 ${Number(anchorPb).toFixed(2)}`, position: 'insideEndTop', color: '#f59e0b', fontSize: 10 },
          }]
        : []

    pbSubChart = echarts.init(pbSubChartRef.value as HTMLDivElement)
    pbSubChart.group = 'ws-linked-group'
    pbSubChart.setOption({
      animation: false,
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'cross' },
        formatter: (params: any) => {
          const p = params?.[0]
          if (!p) return ''
          return `<b>${p.axisValue}</b><br/>PB: ${p.data != null ? Number(p.data).toFixed(2) : '—'}`
        },
      },
      grid: { left: 54, right: 20, top: 18, bottom: 38 },
      xAxis: { type: 'category', data: dates },
      yAxis: { type: 'value', name: 'PB', scale: true, splitNumber: 3 },
      dataZoom: [
        { type: 'inside', startValue: startIdx, endValue: endIdx },
        { type: 'slider', bottom: 4, height: 18, startValue: startIdx, endValue: endIdx },
      ],
      series: [
        {
          name: 'PB',
          type: 'line',
          data: pbSeries,
          smooth: true,
          connectNulls: true,
          showSymbol: false,
          lineStyle: { width: 1.8, color: getCssVar('--warning-color') || '#f59e0b' },
          areaStyle: { color: getCssVar('--warning-color') || '#f59e0b', opacity: 0.08 },
          markLine: anchorLine.length > 0 ? { silent: true, symbol: 'none', data: anchorLine } : undefined,
        },
      ],
    })
    pbSubChart.on('datazoom', () => syncVisibleExtremesFromChart(pbSubChart, colorUp, colorDown))
    echarts.connect('ws-linked-group')
  }
}

const initValuationChart = () => {
  if (!valuationChartRef.value || valuationData.value.length === 0) return
  if (valuationChart) valuationChart.dispose()
  valuationChart = echarts.init(valuationChartRef.value as HTMLDivElement)

  const total = valuationData.value.length
  const startIdx = computeRangeStartIndex(total, chartRange.value)
  const endIdx = total - 1
  const dates = valuationData.value.map((d: any) => d.date)
  const pbs = valuationData.value.map((d: any) => (d.pb != null ? Math.round(d.pb * 100) / 100 : null))
  const pes = valuationData.value.map((d: any) => (d.pe != null ? Math.round(d.pe * 100) / 100 : null))
  const closes = valuationData.value.map((d: any) => (d.close != null ? Math.round(d.close * 100) / 100 : null))

  const anchorPb = activeStock.value?.anchor_pb
  const pbMarkLine =
    anchorPb != null && Number(anchorPb) > 0
      ? {
          silent: true,
          symbol: 'none',
          data: [{
            yAxis: Number(anchorPb),
            lineStyle: { color: '#f59e0b', type: 'dashed', width: 1 },
            label: { formatter: `行业PB锚点 ${Number(anchorPb).toFixed(2)}`, position: 'insideEndTop', fontSize: 10 },
          }],
        }
      : undefined

  const colorPrice = '#3b82f6'
  const colorPb = '#f59e0b'
  const colorPe = '#a855f7'

  valuationChart.setOption({
    animation: false,
    tooltip: { trigger: 'axis', axisPointer: { type: 'cross' } },
    legend: { data: ['股价', 'PB', 'PE(TTM)'], top: 6 },
    grid: { left: 54, right: 96, bottom: 44, top: 38 },
    xAxis: { type: 'category', data: dates },
    yAxis: [
      { type: 'value', name: '股价', position: 'left', scale: true, axisLabel: { color: colorPrice } },
      { type: 'value', name: 'PB', position: 'right', scale: true, axisLabel: { color: colorPb }, splitLine: { show: false } },
      { type: 'value', name: 'PE(TTM)', position: 'right', offset: 46, scale: true, axisLabel: { color: colorPe }, splitLine: { show: false } },
    ],
    dataZoom: [
      { type: 'inside', startValue: startIdx, endValue: endIdx },
      { type: 'slider', bottom: 4, height: 18, startValue: startIdx, endValue: endIdx },
    ],
    series: [
      {
        name: '股价',
        type: 'line',
        data: closes,
        smooth: true,
        showSymbol: false,
        yAxisIndex: 0,
        itemStyle: { color: colorPrice },
        lineStyle: { width: 2, color: colorPrice },
      },
      {
        name: 'PB',
        type: 'line',
        data: pbs,
        smooth: true,
        connectNulls: true,
        showSymbol: false,
        yAxisIndex: 1,
        itemStyle: { color: colorPb },
        lineStyle: { width: 2, color: colorPb },
        markLine: pbMarkLine,
      },
      {
        name: 'PE(TTM)',
        type: 'line',
        data: pes,
        smooth: true,
        connectNulls: true,
        showSymbol: false,
        yAxisIndex: 2,
        itemStyle: { color: colorPe },
        lineStyle: { width: 1.8, color: colorPe },
      },
    ],
  })
}

let fetchToken = 0
const loadStockCharts = async (code: string) => {
  const token = ++fetchToken
  chartsLoading.value = true
  klineData.value = []
  rpsData.value = []
  valuationData.value = []
  visibleExtremes.value = null
  livePrice.value = null

  const encCode = encodeURIComponent(code)
  const [klineRes, rpsRes, valRes] = await Promise.all([
    api.get(`/api/stocks/kline/${encCode}?days=10000`).catch(() => null),
    api.get(`/api/stocks/rps/${encCode}?days=10000`).catch(() => null),
    api.get(`/api/stocks/valuation/${encCode}?days=10000`).catch(() => null),
  ])
  if (token !== fetchToken) return
  chartsLoading.value = false

  if (klineRes?.data?.status === 'success' && Array.isArray(klineRes.data.data)) {
    klineData.value = klineRes.data.data
  }
  if (rpsRes?.data?.status === 'success' && Array.isArray(rpsRes.data.data)) {
    rpsData.value = rpsRes.data.data
  }
  if (valRes?.data?.status === 'success' && Array.isArray(valRes.data.data)) {
    valuationData.value = valRes.data.data
  }

  await nextTick()
  if (activeTab.value === 'linked') setTimeout(() => initLinkedCharts(), 40)
  if (activeTab.value === 'valuation') setTimeout(() => initValuationChart(), 40)

  api.get(`/api/stocks/info/${encodeURIComponent(code)}`).then((res) => {
    if (token === fetchToken && res.data?.status === 'success' && res.data.data?.price > 0) {
      livePrice.value = res.data.data.price
    }
  }).catch(() => {})
}

watch(
  () => [props.visible, activeStock.value?.ts_code] as const,
  async ([vis, code]) => {
    stopAnalysis()
    aiResult.value = ''
    aiError.value = ''
    contextFetchToken++
    transFetchToken++
    transactions.value = []
    transLoading.value = false
    disposeCharts()
    if (!vis) {
      stageResizeObserver?.disconnect()
      stageResizeObserver = null
      overrideStock.value = null
      navStack.value = []
      selfHoldings.value = []
      selfTotalAssets.value = 0
      selfCashBalance.value = 0
      return
    }
    if (code) {
      await nextTick()
      bindStageResizeObserver()
      loadFallbackAccountContext()
      if (activeTab.value === 'transactions') loadTransactions(code)
      await loadStockCharts(code)
    }
  }
)

watch(currentAccountId, () => {
  contextFetchToken++
  transFetchToken++
  selfHoldings.value = []
  selfTotalAssets.value = 0
  selfCashBalance.value = 0
  transactions.value = []
  transLoading.value = false
  tradeDialogVisible.value = false
  editingTransactionId.value = null
  tradePrefill.value = undefined
  if (props.visible && activeStock.value?.ts_code) {
    loadFallbackAccountContext()
    if (activeTab.value === 'transactions') {
      loadTransactions(activeStock.value.ts_code)
    }
  }
})

watch(() => props.stock?.ts_code, () => {
  overrideStock.value = null
  navStack.value = []
})

watch(activeTab, async (tab) => {
  await nextTick()
  if (tab === 'linked') setTimeout(() => initLinkedCharts(), 40)
  if (tab === 'valuation') setTimeout(() => initValuationChart(), 40)
  if (tab === 'transactions' && activeStock.value?.ts_code) loadTransactions(activeStock.value.ts_code)
})

const handleKeydown = (e: KeyboardEvent) => {
  if (!props.visible || tradeDialogVisible.value) return
  const tag = (e.target as HTMLElement | null)?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA') return
  if (e.key === 'ArrowUp' && hasPrev.value) {
    e.preventDefault()
    stepStock(-1)
  } else if (e.key === 'ArrowDown' && hasNext.value) {
    e.preventDefault()
    stepStock(1)
  }
}

const handleResize = () => {
  isMobile.value = window.innerWidth <= 900
  scheduleChartsResize()
}

const onClose = () => {
  stopAnalysis()
  stageResizeObserver?.disconnect()
  stageResizeObserver = null
  disposeCharts()
  emit('update:visible', false)
}

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
  window.addEventListener('resize', handleResize)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
  window.removeEventListener('resize', handleResize)
  if (resizeRafId != null) cancelAnimationFrame(resizeRafId)
  if (zoomUpdateRaf != null) cancelAnimationFrame(zoomUpdateRaf)
  stageResizeObserver?.disconnect()
  stopAnalysis()
  disposeCharts()
})
</script>

<style scoped>
.ws-shell {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--bg-color);
  color: var(--text-color);
}

.ws-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 18px;
  border-bottom: 1px solid var(--border-color);
  background: var(--header-bg);
  flex-shrink: 0;
}

.ws-title-group {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.ws-identity {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.ws-name {
  font-size: 17px;
  font-weight: 700;
  color: var(--text-color);
}

.ws-code {
  font-size: 12.5px;
  color: var(--text-muted);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
}

.ws-ind-tag {
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 5px;
  background: rgba(255, 255, 255, 0.07);
  color: var(--text-secondary);
}

[data-theme="light"] .ws-ind-tag { background: rgba(15, 23, 42, 0.06); }

.ws-held-badge {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 4px;
  font-weight: 600;
  color: var(--primary-color);
  background: rgba(37, 99, 235, 0.14);
}

.ws-ext-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 9px;
  border-radius: 6px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.04);
  color: var(--text-secondary);
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  font-family: inherit;
  transition: color 0.15s ease, border-color 0.15s ease, background 0.15s ease;
}
.ws-ext-btn:hover {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: rgba(10, 132, 255, 0.10);
}

.ws-nav-group {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}

.ws-step-btns {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid var(--border-color);
}

[data-theme="light"] .ws-step-btns { background: rgba(15, 23, 42, 0.04); }

.ws-step-btn, .ws-icon-btn, .ws-close-btn {
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  padding: 4px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-family: inherit;
  transition: background 0.15s, color 0.15s;
}

.ws-icon-btn {
  border: 1px solid var(--border-color);
}

.ws-step-btn:hover:not(:disabled), .ws-icon-btn:hover, .ws-close-btn:hover {
  background: rgba(255, 255, 255, 0.10);
  color: var(--text-color);
}

[data-theme="light"] .ws-step-btn:hover:not(:disabled),
[data-theme="light"] .ws-icon-btn:hover,
[data-theme="light"] .ws-close-btn:hover {
  background: rgba(15, 23, 42, 0.08);
}

.ws-step-btn:disabled { opacity: 0.35; cursor: not-allowed; }
.ws-step-idx { font-size: 11px; color: var(--text-muted); padding: 0 4px; font-variant-numeric: tabular-nums; }
.ws-close-btn { font-size: 15px; padding: 4px 8px; }

/* ── Two-column workspace body ── */
.ws-body {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) clamp(340px, 24vw, 440px);
  overflow: hidden;
}

.ws-stage {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  padding: 12px 16px 14px;
  border-right: 1px solid var(--border-color);
}

.ws-stage-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  margin-bottom: 10px;
  flex-shrink: 0;
}

.ws-stage-bar-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.ws-seg--compact .ws-seg-btn {
  padding: 4px 8px;
}

.ws-extremes-bar {
  display: inline-flex;
  align-items: center;
  gap: 12px;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.ws-ext-hi { color: var(--color-up, #ef4444); }
.ws-ext-lo { color: var(--color-down, #22c55e); }
.ws-extremes-bar small { color: var(--text-muted); font-weight: 400; }

.ws-seg {
  display: inline-flex;
  padding: 2px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
  gap: 2px;
}

[data-theme="light"] .ws-seg { background: rgba(15, 23, 42, 0.045); }

.ws-seg-btn {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 500;
  padding: 4px 10px;
  border-radius: 6px;
  cursor: pointer;
  font-family: inherit;
}

.ws-seg-btn.is-active {
  background: rgba(255, 255, 255, 0.14);
  color: var(--text-color);
  font-weight: 600;
}

[data-theme="light"] .ws-seg-btn.is-active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.ws-stage-hint { font-size: 11.5px; color: var(--text-muted); }

.ws-stage-content {
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.ws-linked-wrap, .ws-full-chart-wrap {
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.ws-chart-loading { flex: 1; min-height: 360px; }
.ws-kline-canvas { flex: 52; min-width: 0; min-height: 220px; width: 100%; overflow: hidden; }
.ws-rps-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 10px;
  padding: 5px 8px 2px;
  border-top: 1px dashed var(--border-color);
  flex-shrink: 0;
}
.ws-rps-toolbar-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
}
.ws-rps-title {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-right: 4px;
  cursor: help;
}
.ws-rps-pill {
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-muted);
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  cursor: pointer;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  transition: all 0.12s ease;
}
.ws-rps-pill.is-active {
  background: rgba(255, 255, 255, 0.08);
}
.ws-rps-pill--m.is-active {
  border-color: var(--color-up, #ef4444);
  color: var(--color-up, #ef4444);
  background: rgba(239, 68, 68, 0.12);
}
.ws-rps-sep {
  width: 1px;
  height: 12px;
  background: var(--border-color);
  margin: 0 4px;
}
.ws-rps-m-lbl {
  font-size: 11px;
  color: var(--text-muted);
}
.ws-rps-latest {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 11.5px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}
.ws-rps-kv small { color: var(--text-muted); margin-right: 2px; }
.ws-rps-kv.is-strong { color: var(--color-up, #ef4444); font-weight: 700; }
.ws-rps-canvas { flex: 24; min-width: 0; min-height: 125px; width: 100%; overflow: hidden; }
.ws-pb-canvas { flex: 24; min-width: 0; min-height: 130px; width: 100%; overflow: hidden; border-top: 1px dashed var(--border-color); }
.ws-val-canvas { flex: 1; min-width: 0; min-height: 420px; width: 100%; overflow: hidden; }

.ws-ai-wrap { flex: 1; min-height: 0; display: flex; flex-direction: column; gap: 10px; overflow-y: auto; }
.ws-trans-wrap { flex: 1; min-height: 0; display: flex; flex-direction: column; gap: 8px; overflow-y: auto; }
.ws-trans-bar { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.ws-trans-count { font-size: 12px; color: var(--text-muted); }
.ws-trans-table { flex: 1; }
.ws-trans-actions { display: flex; align-items: center; justify-content: center; gap: 4px; }
.ws-trans-btn {
  padding: 2px 8px;
  border-radius: 5px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
  color: var(--text-color);
  font-size: 11.5px;
  cursor: pointer;
  font-family: inherit;
}
.ws-trans-btn:hover { background: rgba(255, 255, 255, 0.12); }
.ws-trans-btn--danger { color: var(--danger-color, #ef4444); }
.ws-ai-actions { display: flex; gap: 8px; }
.ws-ai-err { color: var(--el-color-danger); font-size: 13px; }
.ws-ai-loading, .ws-ai-placeholder { color: var(--text-muted); font-size: 13px; }
.ws-ai-result {
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 13px;
  line-height: 1.65;
  padding: 12px;
  border-radius: 8px;
  background: rgba(0, 0, 0, 0.12);
  margin: 0;
}

/* ── Right decision sidebar ── */
.ws-sidebar {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  overflow-y: auto;
  background: rgba(255, 255, 255, 0.015);
}

.ws-card {
  padding: 12px;
  border-radius: 10px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ws-card--buy {
  border-color: rgba(37, 99, 235, 0.30);
  background: rgba(37, 99, 235, 0.06);
}

.ws-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.ws-head-meta { font-size: 11px; font-weight: 400; color: var(--text-muted); }

.ws-price-row { display: flex; flex-direction: column; gap: 6px; }
.ws-price-main { display: flex; align-items: center; justify-content: space-between; }
.ws-price-val { font-size: 22px; font-weight: 700; font-variant-numeric: tabular-nums; }
.ws-score-pill { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; }
.ws-score-pill.score-high { color: var(--success-color); background: rgba(5, 150, 105, 0.14); }
.ws-score-pill.score-mid { color: var(--primary-color); background: rgba(37, 99, 235, 0.14); }
.ws-score-pill.score-low { color: var(--warning-color); background: rgba(217, 119, 6, 0.14); }

.ws-metrics-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.ws-metrics-mini {
  display: flex;
  align-items: center;
  gap: 14px;
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
.ws-metrics-mini small { color: var(--text-muted); }

.ws-buy-hero { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.ws-buy-shares { font-size: 24px; font-weight: 700; font-variant-numeric: tabular-nums; }
.ws-buy-shares.is-positive { color: var(--primary-color); }
.ws-buy-shares.is-zero { color: var(--text-muted); }
.ws-buy-amt { font-size: 13px; font-weight: 600; color: var(--text-secondary); font-variant-numeric: tabular-nums; }
.ws-buy-reason { font-size: 12px; color: var(--text-secondary); }

.ws-constraints-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
}

.ws-c-item {
  padding: 6px 8px;
  border-radius: 7px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

[data-theme="light"] .ws-c-item { background: rgba(255, 255, 255, 0.75); }
.ws-c-item.is-limit { border-color: rgba(37, 99, 235, 0.45); }
.ws-c-lbl { font-size: 10.5px; color: var(--text-muted); }
.ws-c-val { font-size: 12px; font-weight: 600; font-variant-numeric: tabular-nums; }

.ws-trade-actions { display: flex; gap: 8px; margin-top: 2px; }
.ws-buy-btn { flex: 1; margin: 0; }
.ws-sell-btn { flex-shrink: 0; margin: 0; }
.fee-est-badge {
  display: inline-block;
  margin-left: 3px;
  padding: 0 4px;
  font-size: 10px;
  line-height: 15px;
  border-radius: 3px;
  color: #d97706;
  background: rgba(245, 158, 11, 0.16);
  border: 1px solid rgba(245, 158, 11, 0.35);
  font-weight: 600;
  vertical-align: middle;
}

.ws-pos-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
}
.ws-pos-lbl { color: var(--text-muted); }
.ws-pos-val { font-weight: 600; font-variant-numeric: tabular-nums; }
.ws-pos-val small { font-weight: 400; color: var(--text-muted); font-size: 11px; }
.ws-pos-val.is-held { color: var(--primary-color); }
.ws-pos-val.is-ok { color: var(--success-color); }
.ws-pos-val.is-danger { color: var(--danger-color); }
.ws-pos-val.is-muted { color: var(--text-muted); font-weight: 500; }

.ws-ind-bar-wrap { display: flex; flex-direction: column; gap: 5px; }
.ws-progress-track {
  height: 6px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.16);
  overflow: hidden;
}
.ws-progress-fill { height: 100%; border-radius: 999px; transition: width 0.25s ease; }
.ws-progress-fill.is-ok { background: var(--success-color); }
.ws-progress-fill.is-danger { background: var(--danger-color); }

.ws-peer-list { display: flex; flex-direction: column; gap: 6px; }
.ws-peer-row {
  width: 100%;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.03);
  border-radius: 8px;
  padding: 7px 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  cursor: pointer;
  text-align: left;
  font-family: inherit;
  transition: border-color 0.15s, background 0.15s;
}
[data-theme="light"] .ws-peer-row { background: #ffffff; }
.ws-peer-row:hover { border-color: rgba(37, 99, 235, 0.45); background: rgba(37, 99, 235, 0.06); }
.ws-peer-row.is-self { border-color: rgba(37, 99, 235, 0.5); background: rgba(37, 99, 235, 0.09); }

.ws-peer-left { display: flex; flex-direction: column; gap: 1px; min-width: 0; }
.ws-peer-name { font-size: 12.5px; font-weight: 600; color: var(--text-color); display: inline-flex; align-items: center; gap: 4px; }
.ws-self-tag { font-size: 9px; padding: 1px 4px; border-radius: 3px; color: var(--primary-color); background: rgba(37, 99, 235, 0.14); }
.ws-peer-code { font-size: 10.5px; color: var(--text-muted); font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace; }

.ws-peer-right { display: flex; align-items: center; gap: 8px; font-size: 11.5px; font-variant-numeric: tabular-nums; flex-shrink: 0; }
.ws-peer-w { font-weight: 600; color: var(--text-color); }
.ws-peer-mv { color: var(--text-secondary); }
.ws-peer-pnl.chg-up { color: var(--color-up, #ef4444); font-weight: 600; }
.ws-peer-pnl.chg-dn { color: var(--color-down, #22c55e); font-weight: 600; }

.ws-peer-empty { font-size: 12px; color: var(--text-muted); line-height: 1.5; }

@media (max-width: 900px) {
  .ws-body {
    grid-template-columns: 1fr;
    overflow-y: auto;
  }
  .ws-stage {
    border-right: 0;
    border-bottom: 1px solid var(--border-color);
    min-height: 460px;
  }
  .ws-sidebar {
    overflow-y: visible;
  }
}
</style>

<style>
.stock-workspace-drawer {
  max-width: 100vw;
}
.stock-workspace-drawer .el-drawer__body {
  padding: 0;
  overflow: hidden;
  min-width: 0;
}
</style>
